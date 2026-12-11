"""End-to-end test: a fake *old* Nextcloud (SQLite + data dir) migrated into a fake target.

The fake target records every helper/occ call instead of talking to Docker, and
extracts the streamed tar archive into a local directory so the file transfer
code path is exercised for real.
"""
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
import unittest

from ncmigrate.config import load_config
from ncmigrate.migrator import ALL_STEPS, Migrator
from ncmigrate.target import Target, TargetError, _summarize

SCHEMA = """
CREATE TABLE oc_appconfig (appid TEXT, configkey TEXT, configvalue TEXT);
CREATE TABLE oc_users (uid TEXT, displayname TEXT, password TEXT);
CREATE TABLE oc_groups (gid TEXT, displayname TEXT);
CREATE TABLE oc_group_user (gid TEXT, uid TEXT);
CREATE TABLE oc_group_admin (gid TEXT, uid TEXT);
CREATE TABLE oc_preferences (userid TEXT, appid TEXT, configkey TEXT, configvalue TEXT);
CREATE TABLE oc_accounts (uid TEXT, data TEXT);
CREATE TABLE oc_storages (numeric_id INTEGER, id TEXT);
CREATE TABLE oc_filecache (fileid INTEGER, storage INTEGER, path TEXT);
CREATE TABLE oc_share (id INTEGER, share_type INTEGER, share_with TEXT, uid_owner TEXT, uid_initiator TEXT,
  parent INTEGER, item_type TEXT, item_source TEXT, file_source INTEGER, file_target TEXT, permissions INTEGER,
  stime INTEGER, accepted INTEGER, expiration TEXT, token TEXT, password TEXT, label TEXT, note TEXT,
  hide_download INTEGER, attributes TEXT);
CREATE TABLE oc_calendars (id INTEGER, principaluri TEXT, displayname TEXT, uri TEXT, calendarorder INTEGER,
  calendarcolor TEXT, timezone TEXT, components TEXT, transparent INTEGER, description TEXT, deleted_at INTEGER);
CREATE TABLE oc_calendarobjects (id INTEGER, calendardata BLOB, uri TEXT, calendarid INTEGER,
  calendartype INTEGER, deleted_at INTEGER);
CREATE TABLE oc_calendarsubscriptions (id INTEGER, uri TEXT, principaluri TEXT, displayname TEXT, source TEXT,
  calendarcolor TEXT, calendarorder INTEGER, refreshrate TEXT, striptodos INTEGER, stripalarms INTEGER,
  stripattachments INTEGER);
CREATE TABLE oc_addressbooks (id INTEGER, principaluri TEXT, displayname TEXT, uri TEXT, description TEXT);
CREATE TABLE oc_cards (id INTEGER, addressbookid INTEGER, carddata BLOB, uri TEXT);
CREATE TABLE oc_user_oidc (id INTEGER, user_id TEXT, display_name TEXT);
CREATE TABLE oc_user_oidc_providers (id INTEGER, identifier TEXT, client_id TEXT, client_secret TEXT,
  discovery_endpoint TEXT, scope TEXT);
"""
ENTRA_UID = "9f2c4e6a8b0d1f3e5a7c9e1b3d5f7a9c2e4f6a8b0c2d4e6f8a0b2c4d6e8f0a1b"

VEVENT = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:e1\r\nSUMMARY:Test\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
VCARD = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Jane\r\nEND:VCARD\r\n"


def build_source(root: str) -> str:
    data = os.path.join(root, "data")
    os.makedirs(data)
    db = sqlite3.connect(os.path.join(data, "owncloud.db"))
    db.executescript(SCHEMA)
    q = db.execute
    for row in [("core", "installedversion", "25.0.13.2"), ("core", "shareapi_allow_links", "yes"),
                ("core", "installed_version", "x"), ("theming", "name", "OldCloud"),
                ("theming", "cachebuster", "12"), ("calendar", "enabled", "yes"),
                ("files", "enabled", "yes"), ("deck", "enabled", '["staff"]'), ("music", "enabled", "no")]:
        q("INSERT INTO oc_appconfig VALUES (?,?,?)", row)
    q("INSERT INTO oc_users VALUES ('alice','Alice A','3|$argon2id$v=19$m=65536,t=4,p=1$abc$def')")
    q("INSERT INTO oc_users VALUES ('bob','Bob B','1|$2y$10$xyz')")
    q("INSERT INTO oc_users VALUES ('carol','Carol','1|$2y$10$qqq')")
    q("INSERT INTO oc_groups VALUES ('staff','Staff Team')")
    q("INSERT INTO oc_groups VALUES ('admin','admin')")
    q("INSERT INTO oc_group_user VALUES ('staff','alice')")
    q("INSERT INTO oc_group_user VALUES ('staff','bob')")
    q("INSERT INTO oc_group_admin VALUES ('staff','alice')")
    for row in [("alice", "settings", "email", "alice@example.com"), ("alice", "files", "quota", "10 GB"),
                ("alice", "core", "lang", "de"), ("alice", "login", "lastLogin", "1700000000"),
                ("bob", "core", "enabled", "false")]:
        q("INSERT INTO oc_preferences VALUES (?,?,?,?)", row)
    q("INSERT INTO oc_accounts VALUES ('alice', ?)",
      (json.dumps({"phone": {"value": "+491234", "scope": "contacts", "verified": "0"}}),))
    q("INSERT INTO oc_storages VALUES (1, 'home::alice')")
    q("INSERT INTO oc_storages VALUES (2, 'local::/data/__groupfolders/1')")
    q("INSERT INTO oc_filecache VALUES (10, 1, 'files/Docs')")
    q("INSERT INTO oc_filecache VALUES (11, 1, 'files/Docs/a.txt')")
    q("INSERT INTO oc_filecache VALUES (20, 2, 'files/x')")
    share = ("INSERT INTO oc_share (id, share_type, share_with, uid_owner, uid_initiator, parent, item_type, "
             "file_source, file_target, permissions, stime, accepted, expiration, token, password) "
             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
    q(share, (1, 0, "bob", "alice", "alice", None, "folder", 10, "/Docs", 31, 1700000000, 1, None, None, None))
    q(share, (2, 3, None, "alice", "alice", None, "file", 11, "/a.txt", 1, 1700000000, 0,
              "2030-01-01 00:00:00", "AbCdEfGh12345", "3|$argon2id$hash"))
    q(share, (3, 6, "x@remote", "alice", "alice", None, "file", 11, "/a.txt", 1, 0, 0, None, None, None))
    q(share, (4, 1, "staff", "alice", "alice", None, "folder", 20, "/x", 31, 0, 0, None, None, None))
    q(share, (5, 0, "ghost", "alice", "alice", None, "file", 999, "/gone", 1, 0, 0, None, None, None))
    q("INSERT INTO oc_calendars VALUES (1,'principals/users/alice','Personal','personal',0,'#0082c9',"
      "NULL,'VEVENT,VTODO',0,NULL,NULL)")
    q("INSERT INTO oc_calendars VALUES (2,'principals/users/alice','Birthdays','contact_birthdays',0,NULL,"
      "NULL,'VEVENT',0,NULL,NULL)")
    q("INSERT INTO oc_calendars VALUES (3,'principals/users/alice','Deleted','old',0,NULL,NULL,'VEVENT',0,NULL,123)")
    q("INSERT INTO oc_calendarobjects VALUES (1, ?, 'e1.ics', 1, 0, NULL)", (VEVENT,))
    q("INSERT INTO oc_calendarobjects VALUES (2, ?, 'e2.ics', 1, 0, 99)", (VEVENT,))   # in trash
    q("INSERT INTO oc_calendarobjects VALUES (3, ?, 'b.ics', 2, 0, NULL)", (VEVENT,))
    q("INSERT INTO oc_calendarsubscriptions VALUES (1,'holidays','principals/users/alice','Holidays',"
      "'https://example.com/h.ics','#ff0000',1,'P1D',0,1,1)")
    q("INSERT INTO oc_addressbooks VALUES (1,'principals/users/alice','Contacts','contacts',NULL)")
    q("INSERT INTO oc_cards VALUES (1, 1, ?, 'c1.vcf')", (VCARD,))
    q("INSERT INTO oc_user_oidc VALUES (1, ?, 'Erin Entra')", (ENTRA_UID,))
    q("INSERT INTO oc_user_oidc_providers VALUES (1, 'Entra', 'client-123', 'enc-secret', "
      "'https://login.microsoftonline.com/tenant/v2.0/.well-known/openid-configuration', 'openid email profile')")
    q("INSERT INTO oc_appconfig VALUES ('user_oidc', 'provider-1-uniqueUid', '1')")
    q("INSERT INTO oc_appconfig VALUES ('user_oidc', 'provider-1-mappingUid', 'sub')")
    q("INSERT INTO oc_preferences VALUES (?, 'settings', 'email', 'erin@example.com')", (ENTRA_UID,))
    db.commit()
    db.close()

    files = os.path.join(data, "alice", "files")
    os.makedirs(os.path.join(files, "Docs", "Empty"))
    with open(os.path.join(files, "Docs", "a.txt"), "w") as fh:
        fh.write("hello")
    with open(os.path.join(files, "ünïcödé.bin"), "wb") as fh:
        fh.write(os.urandom(4096))
    with open(os.path.join(files, ".DS_Store"), "w") as fh:
        fh.write("junk")
    os.utime(os.path.join(files, "Docs", "a.txt"), (1600000000, 1600000000))
    os.makedirs(os.path.join(data, "alice", "files_versions", "Docs"))
    with open(os.path.join(data, "alice", "files_versions", "Docs", "a.txt.v1599999999"), "w") as fh:
        fh.write("hell")
    av = os.path.join(data, "appdata_oc123", "avatar", "alice")
    os.makedirs(av)
    with open(os.path.join(av, "avatar.png"), "wb") as fh:
        fh.write(b"\x89PNG fake")

    cfg_dir = os.path.join(root, "config")
    os.makedirs(cfg_dir)
    with open(os.path.join(cfg_dir, "config.php"), "w") as fh:
        fh.write(f"""<?php
$CONFIG = array (
  'instanceid' => 'oc123',
  'datadirectory' => '/var/www/old/data',
  'dbtype' => 'sqlite3',
  'dbname' => 'owncloud',
  'default_language' => 'de',
  'mail_smtphost' => 'smtp.example.com',
  'mail_smtpport' => 587,
  'secret' => 'must-not-be-copied',
);
""")
    return root


class FakeTarget(Target):
    def __init__(self, cfg, dry_run=False, extract_to=None):
        super().__init__(cfg, dry_run)
        self.ops = []
        self.occ_calls = []
        self.stdin_calls = []
        self.extract_to = extract_to
        self.existing_users = {"admin"}
        self.dav_failures = 0

    def helper(self, ops):
        out = []
        for op in ops:
            self.ops.append(op)
            name = op["op"]
            if name == "ping":
                out.append({"ok": True, "version": "32.0.0", "dbtype": "pgsql", "datadirectory": "/mnt/ncdata",
                            "php": "8.3"})
            elif name == "user_exists":
                out.append({"ok": True, "exists": op["uid"] in self.existing_users})
            elif name == "provision_sso_user":
                self.existing_users.add(op["uid"])
                out.append({"ok": True, "created": True})
            elif name == "ensure_user":
                if not op["create"] and op["uid"] not in self.existing_users:
                    out.append({"ok": False, "error": "user does not exist and creation is disabled"})
                    continue
                created = op["uid"] not in self.existing_users
                self.existing_users.add(op["uid"])
                out.append({"ok": True, "created": created, "warnings": []})
            elif name in ("import_calendar", "import_addressbook"):
                n = len(op.get("objects") or op.get("cards") or [])
                f = min(n, self.dav_failures)
                out.append({"ok": True, "created": True, "imported": n - f, "skipped": 0, "failed": f})
            elif name == "create_share" and op["share_with"] == "ghost":
                out.append({"ok": False, "error": "should not be called"})
            elif name == "user_stats":
                out.append({"ok": True, "files": 2, "bytes": 4101, "calendar_objects": 1, "cards": 1})
            else:
                out.append({"ok": True, "created": True})
        return out

    def occ(self, *args, check=True, write=True):
        self.occ_calls.append(args)
        return "installed enabled"

    def occ_json(self, *args):
        self.occ_calls.append(args)
        if args[0] == "app:list":
            return {"enabled": {"files": "1", "activity": "1"}, "disabled": {"deck": "1"}}
        return {}

    def occ_stdin(self, data, *args):
        self.stdin_calls.append((args, json.loads(data)))
        return ""

    def run(self, cmd, input=None, check=True, timeout=None):
        class P:
            stdout = b"1000\n1000\n"
            stderr = b""
            returncode = 0
        return P()

    def _docker_cmd(self, cmd, interactive, user=None):
        dest = os.path.join(self.extract_to, cmd[-1].rsplit("/", 1)[-1])
        code = ("import sys,tarfile,os; d=sys.argv[1]; os.makedirs(d, exist_ok=True); "
                "tarfile.open(fileobj=sys.stdin.buffer, mode='r|').extractall(d, filter='data')")
        return [sys.executable, "-c", code, dest]

    def scan_user(self, uid):
        self.occ_calls.append(("files:scan", uid))


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ncm-test-")
        build_source(os.path.join(self.tmp, "old"))
        self.target_dir = os.path.join(self.tmp, "newdata")
        cfg_path = os.path.join(self.tmp, "config.yaml")
        with open(cfg_path, "w") as fh:
            fh.write(f"""
source:
  config_php: {json.dumps(os.path.join(self.tmp, 'old', 'config', 'config.php'))}
  data_dir: {json.dumps(os.path.join(self.tmp, 'old', 'data'))}
migration:
  state_file: {json.dumps(os.path.join(self.tmp, 'state.json'))}
  apps:
    mode: install
""")
        self.cfg = load_config(cfg_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **kw):
        m = Migrator(self.cfg, **kw)
        m.tgt = FakeTarget(self.cfg.target, dry_run=kw.get("dry_run", False), extract_to=self.target_dir)
        return m

    def test_inspect(self):
        m = self.make()
        r = m.inspect()
        self.assertEqual(r["source_version"], "25.0.13.2")
        self.assertEqual(r["users_total"], 4)
        self.assertEqual(r["users_by_backend"], {"Database": 3, "OIDC": 1})
        prov = r["sso"]["oidc_providers"][0]
        self.assertEqual(prov["identifier"], "Entra")
        self.assertNotIn("client_secret", prov)
        self.assertEqual(prov["settings"], {"provider-1-uniqueUid": "1", "provider-1-mappingUid": "sub"})
        self.assertTrue(any("Entra" in w for w in r["warnings"]))
        self.assertEqual(r["shares_by_type"]["remote(federated)"], 1)
        alice = next(u for u in r["per_user"] if u["uid"] == "alice")
        self.assertEqual(alice["files"], 2)  # .DS_Store skipped
        self.assertEqual(alice["calendars"], 2)
        m.close()

    def test_full_migration(self):
        m = self.make()
        m.migrate(["settings", "apps", "groups", "users", "files", "shares", "calendars", "contacts"])
        t = m.tgt
        ops = {}
        for op in t.ops:
            ops.setdefault(op["op"], []).append(op)

        # settings
        (args, payload), = t.stdin_calls
        self.assertEqual(args, ("config:import",))
        self.assertEqual(payload["system"], {"default_language": "de", "mail_smtphost": "smtp.example.com",
                                             "mail_smtpport": 587})
        self.assertEqual(payload["apps"]["core"], {"shareapi_allow_links": "yes"})
        self.assertEqual(payload["apps"]["theming"], {"name": "OldCloud"})

        # apps: calendar installed+enabled, deck enabled for group staff, activity paused/resumed
        self.assertIn(("app:install", "--keep-disabled", "calendar"), t.occ_calls)
        self.assertIn(("app:enable", "deck", "-g", "staff"), t.occ_calls)
        self.assertIn(("app:disable", "activity"), t.occ_calls)
        self.assertEqual(t.occ_calls[-1], ("app:enable", "activity"))

        # users
        users = {o["uid"]: o for o in ops["ensure_user"]}
        self.assertEqual(set(users), {"alice", "bob", "carol", ENTRA_UID})
        # Entra user: provisioned with the exact old id first, never created as a local account
        self.assertEqual([(o["uid"], o["backend"]) for o in ops["provision_sso_user"]], [(ENTRA_UID, "OIDC")])
        self.assertLess(t.ops.index(ops["provision_sso_user"][0]), t.ops.index(users[ENTRA_UID]))
        self.assertFalse(users[ENTRA_UID]["create"])
        self.assertNotIn("password_hash", users[ENTRA_UID])
        self.assertEqual(users[ENTRA_UID]["email"], "erin@example.com")
        self.assertFalse(any(ENTRA_UID in p for p in m.problems))
        a = users["alice"]
        self.assertEqual(a["email"], "alice@example.com")
        self.assertEqual(a["quota"], "10 GB")
        self.assertEqual(a["groups"], ["staff"])
        self.assertEqual(a["subadmin_groups"], ["staff"])
        self.assertTrue(a["password_hash"].startswith("3|$argon2id"))
        self.assertIn(["core", "lang", "de"], a["preferences"])
        self.assertNotIn(["login", "lastLogin", "1700000000"], a["preferences"])
        self.assertEqual(a["account"]["phone"]["value"], "+491234")
        self.assertTrue(a["avatar_b64"])
        self.assertFalse(users["bob"]["enabled"])

        # files: streamed, junk skipped, mtime preserved, versions included
        dest = os.path.join(self.target_dir, "alice")
        self.assertTrue(os.path.isfile(os.path.join(dest, "files", "Docs", "a.txt")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "files", "ünïcödé.bin")))
        self.assertTrue(os.path.isdir(os.path.join(dest, "files", "Docs", "Empty")))
        self.assertFalse(os.path.exists(os.path.join(dest, "files", ".DS_Store")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "files_versions", "Docs", "a.txt.v1599999999")))
        self.assertEqual(int(os.path.getmtime(os.path.join(dest, "files", "Docs", "a.txt"))), 1600000000)
        self.assertIn(("files:scan", "alice"), t.occ_calls)
        self.assertNotIn(("files:scan", "bob"), t.occ_calls)   # no data dir

        # shares: user + link created; federated, groupfolder and orphan skipped
        shares = {o["source_id"]: o for o in ops["create_share"]}
        self.assertEqual(set(shares), {1, 2})
        self.assertEqual(shares[1]["path"], "Docs")
        self.assertEqual(shares[2]["token"], "AbCdEfGh12345")
        self.assertEqual(shares[2]["password"], "3|$argon2id$hash")
        self.assertTrue(any("not in the owner's home storage" in p for p in m.problems))
        self.assertTrue(any("orphaned" in p for p in m.problems))

        # calendars: birthday + deleted calendars and trashed objects skipped
        cals = ops["import_calendar"]
        self.assertEqual([c["uri"] for c in cals], ["personal"])
        self.assertEqual([o["uri"] for o in cals[0]["objects"]], ["e1.ics"])
        self.assertIn("BEGIN:VEVENT", cals[0]["objects"][0]["data"])
        self.assertEqual(ops["import_subscription"][0]["props"]["source"], "https://example.com/h.ics")
        self.assertEqual(ops["import_addressbook"][0]["cards"][0]["uri"], "c1.vcf")

        # state allows resume: second run does nothing, global steps included
        m2 = self.make()
        m2.migrate(ALL_STEPS)
        names = [o["op"] for o in m2.tgt.ops]
        self.assertNotIn("ensure_user", names)
        self.assertNotIn("ensure_group", names)
        self.assertNotIn("create_share", names)
        self.assertNotIn("import_calendar", names)
        self.assertEqual(m2.tgt.stdin_calls, [])

        # --force repeats the global steps
        m3 = self.make(force=True)
        m3.migrate(["settings", "groups"])
        self.assertEqual(len(m3.tgt.stdin_calls), 1)
        self.assertIn("ensure_group", [o["op"] for o in m3.tgt.ops])
        m.close()
        m2.close()
        m3.close()

    def test_failed_dav_items_are_retried(self):
        m = self.make()
        m.tgt.dav_failures = 1
        m.migrate(["calendars", "contacts"])
        self.assertTrue(any("failed to import" in p for p in m.problems))
        m2 = self.make()
        m2.migrate(["calendars", "contacts"])
        names = [o["op"] for o in m2.tgt.ops]
        self.assertIn("import_calendar", names)
        self.assertIn("import_addressbook", names)
        m.close()
        m2.close()

    def test_dry_run_log_hides_secrets(self):
        s = _summarize({"op": "create_share", "owner": "alice", "token": "AbCdEfGh12345",
                        "password": "3|$argon2id$hash", "avatar_b64": "QUJD"})
        self.assertIn("alice", s)
        for secret in ("AbCdEfGh12345", "argon2id", "QUJD"):
            self.assertNotIn(secret, s)

    def test_helper_result_count_mismatch(self):
        class Short(Target):
            def install_helper(self):
                pass

            def run(self, cmd, input=None, check=True, timeout=None):
                class P:
                    stdout = b'NCMIGRATE-RESULT:{"results": [{"ok": true}]}\n'
                    stderr = b""
                    returncode = 0
                return P()
        t = Short(self.cfg.target)
        with self.assertRaises(TargetError):
            t.helper([{"op": "ensure_group", "gid": "a"}, {"op": "ensure_group", "gid": "b"}])

    def test_verify(self):
        m = self.make()
        rows = {r["uid"]: r for r in m.verify()}
        self.assertTrue(rows["alice"]["match"], rows["alice"])
        self.assertEqual(rows["alice"]["src_cal"], 1)
        m.close()

    def test_aio_preset(self):
        vols = os.path.join(self.tmp, "volumes")
        cfgdir = os.path.join(vols, "nextcloud_aio_nextcloud", "_data", "config")
        os.makedirs(cfgdir)
        with open(os.path.join(cfgdir, "config.php"), "w") as fh:
            fh.write("<?php $CONFIG = array('dbtype' => 'pgsql', 'dbhost' => 'nextcloud-aio-database:5432', "
                     "'dbname' => 'nextcloud_database', 'dbuser' => 'oc_nextcloud', 'dbpassword' => 'pw', "
                     "'datadirectory' => '/mnt/ncdata', 'instanceid' => 'ocaio1');")
        path = os.path.join(self.tmp, "aio.yaml")
        with open(path, "w") as fh:
            fh.write(f"source:\n  aio:\n    volumes_dir: {json.dumps(vols)}\n")
        c = load_config(path)
        self.assertEqual(c.source_db.type, "pgsql")
        self.assertEqual((c.source_db.host, c.source_db.port), ("127.0.0.1", 55432))
        self.assertEqual(c.source_db.name, "nextcloud_database")
        self.assertEqual(c.source_db.user, "oc_nextcloud")
        self.assertEqual(c.source_data_dir, os.path.join(vols, "nextcloud_aio_nextcloud_data", "_data"))
        self.assertEqual(c.instance_id, "ocaio1")

    def test_user_filter(self):
        m = self.make(only_users=["alice", "nobody"])
        self.assertEqual(list(m.selected_users()), ["alice"])
        self.assertTrue(any("nobody" in p for p in m.problems))
        m.close()


if __name__ == "__main__":
    unittest.main()
