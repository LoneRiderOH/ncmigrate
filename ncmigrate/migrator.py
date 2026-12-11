"""Migration orchestration: inspect -> migrate (steps) -> verify."""
from __future__ import annotations

import base64
import contextlib
import fnmatch
import json
import logging
import time
from typing import Any, Iterable, Iterator

from .config import Config
from .source import SourceData, SourceDatabase
from .state import State
from .target import Target, TargetError

log = logging.getLogger(__name__)

ALL_STEPS = ["settings", "apps", "groups", "users", "files", "shares", "calendars", "contacts"]

SHARE_TYPES = {"user": 0, "group": 1, "link": 3, "email": 4}
SHARE_TYPE_NAMES = {0: "user", 1: "group", 2: "usergroup(internal)", 3: "link", 4: "email",
                    5: "contact", 6: "remote(federated)", 7: "circle", 8: "guest", 9: "remote_group",
                    10: "room(talk)", 11: "userroom", 12: "deck", 13: "deck_user", 15: "sciencemesh"}

# Calendar objects / cards per helper call (keeps JSON payloads reasonable)
DAV_CHUNK = 400
USER_BATCH = 20
SHARE_BATCH = 50


def _chunks(items: list, n: int) -> Iterator[list]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


def _match_app_key(patterns: Iterable[str], app: str, key: str) -> bool:
    return any(fnmatch.fnmatchcase(f"{app}:{key}", p) for p in patterns)


class Migrator:
    def __init__(self, cfg: Config, dry_run: bool = False, force: bool = False,
                 only_users: list[str] | None = None):
        self.cfg = cfg
        self.m = cfg.migration
        self.dry_run = dry_run
        self.force = force
        self.only_users = only_users or []
        self.src = SourceDatabase(cfg.source_db)
        self.data = SourceData(cfg)
        self.tgt = Target(cfg.target, dry_run=dry_run)
        self.state = State(self.m["state_file"], readonly=dry_run)
        self.problems: list[str] = []
        self._pref_cache: dict[str, list[dict]] = {}

    def close(self):
        self.src.close()

    def problem(self, msg: str):
        log.warning(msg)
        self.problems.append(msg)

    # ================================================================== user selection
    def _source_users(self) -> dict[str, dict]:
        """uid -> {displayname, password, backend}"""
        users = {u["uid"]: {**u, "backend": "Database"} for u in self.src.db_users()}
        for uid in self.src.ldap_users():
            users.setdefault(uid, {"uid": uid, "displayname": None, "password": None, "backend": "LDAP"})
        for uid, info in self.src.sso_users().items():
            users.setdefault(uid, {"uid": uid, "displayname": info["displayname"], "password": None,
                                   "backend": info["backend"]})
        return users

    def selected_users(self) -> dict[str, dict]:
        ucfg = self.m["users"]
        users = self._source_users()
        include = set(self.only_users or ucfg.get("include") or [])
        exclude = set(ucfg.get("exclude") or [])
        out = {}
        for uid, info in sorted(users.items()):
            if include and uid not in include:
                continue
            if uid in exclude:
                continue
            out[uid] = info
        if not ucfg.get("include_disabled", True):
            disabled = {uid for uid in out if self._pref(uid, "core", "enabled") == "false"}
            for uid in disabled:
                out.pop(uid)
        missing = include - set(users)
        for uid in sorted(missing):
            self.problem(f"Requested user '{uid}' does not exist on the source")
        return out

    def _prefs(self, uid: str) -> list[dict]:
        if uid not in self._pref_cache:
            self._pref_cache[uid] = self.src.preferences(uid)
        return self._pref_cache[uid]

    def _pref(self, uid: str, app: str, key: str) -> str | None:
        for p in self._prefs(uid):
            if p["appid"] == app and p["configkey"] == key:
                return p["configvalue"]
        return None

    # ================================================================== inspect
    def inspect(self) -> dict:
        r: dict[str, Any] = {}
        r["source_version"] = self.src.version() or self.cfg.source_php_config.get("version")
        r["source_db"] = self.cfg.source_db.type
        r["source_data_dir"] = self.cfg.source_data_dir
        users = self._source_users()
        r["users_total"] = len(users)
        r["users_by_backend"] = {}
        for u in users.values():
            r["users_by_backend"][u["backend"]] = r["users_by_backend"].get(u["backend"], 0) + 1
        r["groups_total"] = len(self.src.groups())
        r["encryption_enabled"] = self.src.encryption_enabled()
        r["object_store"] = self.src.uses_object_store()
        r["external_storage_mounts"] = self.src.external_mounts_count()
        r["groupfolders"] = self.src.groupfolders_count()
        r["calendar_and_addressbook_shares"] = self.src.dav_shares_count()
        apps = self.src.enabled_apps()
        r["enabled_apps"] = sorted(apps)

        share_counts: dict[str, int] = {}
        for s in self.src.shares():
            name = SHARE_TYPE_NAMES.get(int(s["share_type"]), str(s["share_type"]))
            share_counts[name] = share_counts.get(name, 0) + 1
        r["shares_by_type"] = share_counts

        per_user = []
        total_files = total_bytes = 0
        for uid in sorted(self.selected_users()):
            files, size = self.data.usage(uid, "files", self.m["files"]["skip_patterns"])
            total_files += files
            total_bytes += size
            per_user.append({"uid": uid, "files": files, "bytes": size, "has_data_dir": self.data.exists(uid),
                             "calendars": len(self.src.calendars(uid)),
                             "addressbooks": len(self.src.addressbooks(uid))})
        r["per_user"] = per_user
        r["total_files"] = total_files
        r["total_bytes"] = total_bytes

        try:
            r["target"] = self.tgt.helper_one({"op": "ping"})
        except Exception as e:  # noqa: BLE001
            r["target"] = {"ok": False, "error": str(e)}

        warnings = []
        if r["encryption_enabled"]:
            warnings.append("Server-side encryption is enabled on the source. Files on disk are encrypted and "
                            "cannot be copied as-is. Decrypt first (occ encryption:decrypt-all on the old "
                            "server) or set migration.files.allow_encrypted only if you know what you are doing.")
        if r["object_store"]:
            warnings.append("Source uses S3/Swift primary object storage - file contents are not in the data "
                            "directory. The files step will not work; migrate files via WebDAV/rclone instead.")
        if r["external_storage_mounts"]:
            warnings.append(f"{r['external_storage_mounts']} external storage mount(s) found - recreate them "
                            "on the target (occ files_external:export / import).")
        if r["groupfolders"]:
            warnings.append(f"{r['groupfolders']} Team/Group folder(s) found - not migrated automatically; "
                            "see README (Group folders).")
        if r["calendar_and_addressbook_shares"]:
            warnings.append(f"{r['calendar_and_addressbook_shares']} calendar/address book share(s) found - "
                            "these must be re-shared manually after migration.")
        if r["users_by_backend"].get("LDAP"):
            warnings.append("LDAP users present: configure the LDAP backend on the new server (same settings, "
                            "same internal username attribute) BEFORE running the users step.")
        r["sso"] = self.sso_report()
        if r["users_by_backend"].get("OIDC"):
            warnings.append("OpenID Connect (e.g. Microsoft Entra ID) users present: install user_oidc on the new "
                            "server and recreate the provider with the SAME identifier and SAME uid mapping / "
                            "unique-uid settings (see 'SSO' section) BEFORE the users step, then do a pilot login.")
        if r["users_by_backend"].get("SAML"):
            warnings.append("SAML users present: install user_saml on the new server and configure it with the "
                            "same uid mapping attribute BEFORE the users step.")
        if "sociallogin" in apps:
            warnings.append("Social Login app in use: its users are normal accounts and are migrated; reconfigure "
                            "the provider on the new server with the SAME internal name so logins map to the "
                            "same accounts.")
        r["warnings"] = warnings
        return r

    def sso_report(self) -> dict:
        """Old SSO configuration, so it can be recreated identically on the new server."""
        rep: dict[str, Any] = {}
        providers = self.src.oidc_providers()
        if providers:
            settings = self.src.app_settings("user_oidc")
            rep["oidc_providers"] = []
            for p in providers:
                pid = str(p.get("id"))
                ps = {k: v for k, v in settings.items()
                      if k.startswith(f"provider-{pid}-") or k.startswith(f"provider_{pid}_")}
                rep["oidc_providers"].append({**p, "settings": ps})
            rep["oidc_global_settings"] = {k: v for k, v in settings.items()
                                           if not k.startswith("provider") and k not in ("enabled", "installed_version",
                                                                                          "types")}
        if self.src.table_exists("user_saml_configurations") or "user_saml" in self.src.enabled_apps():
            settings = {k: v for k, v in self.src.app_settings("user_saml").items()
                        if k not in ("installed_version", "enabled", "types")}
            for c in self.src.saml_configurations():
                for k, v in c["configuration"].items():
                    if "privateKey" in k or "password" in k.lower():
                        v = "***hidden***" if v else ""
                    settings[f"provider-{c['id']}:{k}"] = v
            rep["saml_settings"] = settings
        return rep

    # ================================================================== migrate
    def migrate(self, steps: list[str]):
        steps = [s for s in ALL_STEPS if s in steps]
        ping = self.tgt.helper_one({"op": "ping"})
        if not ping.get("ok"):
            raise TargetError(f"Target helper not working: {ping}")
        log.info("Target Nextcloud %s (%s), data dir %s", ping["version"], ping["dbtype"], ping["datadirectory"])
        if not self.tgt.cfg.get("data_dir"):
            self.tgt._data_dir = ping["datadirectory"]

        quiet = any(s in steps for s in ("shares", "calendars", "contacts"))
        with (self._activity_paused() if quiet and self.m.get("pause_activity", True) else contextlib.nullcontext()):
            for step in steps:
                # only the global steps (settings, apps, groups) are recorded as done
                if not self.force and self.state.step_done(step):
                    log.info("step %s already done - skipped (use --force to repeat it)", step)
                    continue
                t0 = time.time()
                log.info("========== step: %s ==========", step)
                getattr(self, f"step_{step}")()
                log.info("step %s finished in %.0fs", step, time.time() - t0)

        if self.problems:
            log.warning("Finished with %d problem(s):", len(self.problems))
            for p in self.problems:
                log.warning("  - %s", p)
        else:
            log.info("Finished without problems.")

    @contextlib.contextmanager
    def _activity_paused(self):
        """Disable the activity app while bulk-importing so users' streams are not flooded."""
        was_enabled = False
        try:
            apps = self.tgt.occ_json("app:list") or {}
            was_enabled = "activity" in (apps.get("enabled") or {})
        except Exception as e:  # noqa: BLE001
            log.debug("could not list apps: %s", e)
        if was_enabled:
            log.info("Temporarily disabling the activity app during bulk import")
            self.tgt.occ("app:disable", "activity", check=False)
        try:
            yield
        finally:
            if was_enabled:
                log.info("Re-enabling the activity app")
                self.tgt.occ("app:enable", "activity", check=False)

    # ------------------------------------------------------------------ settings
    def step_settings(self):
        scfg = self.m["settings"]
        php = self.cfg.source_php_config
        system: dict[str, Any] = {}
        if not php:
            self.problem("source.config_php not set - system settings (mail server, defaults, ...) skipped")
        for key in scfg["system_keys"]:
            if key in php:
                system[key] = php[key]

        apps: dict[str, dict[str, str]] = {}
        for row in self.src.appconfig():
            app, key, val = row["appid"], row["configkey"], row["configvalue"]
            if val is None:
                continue
            if not _match_app_key(scfg["app_keys"], app, key):
                continue
            if _match_app_key(scfg["app_key_blocklist"], app, key):
                continue
            apps.setdefault(app, {})[key] = str(val)

        payload = {"system": system, "apps": apps}
        log.info("Importing %d system key(s): %s", len(system), ", ".join(sorted(system)) or "-")
        log.info("Importing app config for %d app(s): %s", len(apps),
                 ", ".join(f"{a}({len(v)})" for a, v in sorted(apps.items())) or "-")
        if "theming" in apps:
            log.info("Note: theming logo/background images are not migrated - re-upload them in "
                     "Administration settings > Theming.")
        if system or apps:
            self.tgt.occ_stdin(json.dumps(payload).encode("utf-8"), "config:import")
        self.state.mark_step("settings")

    # ------------------------------------------------------------------ apps
    def step_apps(self):
        acfg = self.m["apps"]
        src_apps = self.src.enabled_apps()
        tgt = self.tgt.occ_json("app:list") or {}
        tgt_enabled = set((tgt.get("enabled") or {}).keys())
        tgt_disabled = set((tgt.get("disabled") or {}).keys())
        excluded = set(acfg.get("exclude") or [])

        to_enable, to_install = [], []
        for app, value in sorted(src_apps.items()):
            if app in excluded or app in tgt_enabled:
                continue
            (to_enable if app in tgt_disabled else to_install).append((app, value))

        log.info("Apps enabled on source but not on target: %d to enable, %d to install",
                 len(to_enable), len(to_install))
        for app, _ in to_enable + to_install:
            log.info("  - %s", app)
        if acfg.get("mode") != "install":
            log.info("apps.mode is 'report' - nothing changed. Set apps.mode: install to install them.")
            return

        for app, value in to_install:
            out = self.tgt.occ("app:install", "--keep-disabled", app, check=False)
            if "installed" not in out.lower() and not self.dry_run:
                self.problem(f"App '{app}' could not be installed (not in app store or incompatible): "
                             f"{out.strip()[:200]}")
                continue
            to_enable.append((app, value))
        for app, value in to_enable:
            args = ["app:enable", app]
            if value and value.startswith("["):
                with contextlib.suppress(ValueError):
                    for gid in json.loads(value):
                        args += ["-g", gid]
            out = self.tgt.occ(*args, check=False)
            if "enabled" not in out.lower() and not self.dry_run:
                self.problem(f"App '{app}' could not be enabled: {out.strip()[:200]}")
        self.state.mark_step("apps")

    # ------------------------------------------------------------------ groups
    def step_groups(self):
        excluded = set(self.m["groups"].get("exclude") or [])
        groups = [g for g in self.src.groups() if g["gid"] not in excluded]
        ops = [{"op": "ensure_group", "gid": g["gid"], "display_name": g.get("displayname")} for g in groups]
        created = 0
        for batch in _chunks(ops, 200):
            for op, res in zip(batch, self.tgt.helper(batch)):
                if not res.get("ok"):
                    self.problem(f"group {op['gid']}: {res.get('error')}")
                elif res.get("created"):
                    created += 1
        log.info("Groups: %d processed, %d created", len(ops), created)
        self.state.mark_step("groups", groups=len(ops))

    # ------------------------------------------------------------------ users
    def _user_op(self, uid: str, info: dict, memberships: dict, admins: dict) -> dict:
        ucfg = self.m["users"]
        excluded_groups = set(self.m["groups"].get("exclude") or [])
        prefs = self._prefs(uid)
        op: dict[str, Any] = {
            "op": "ensure_user",
            "uid": uid,
            "create": info["backend"] == "Database",
            "display_name": info.get("displayname") or None,
            "email": self._pref(uid, "settings", "email"),
            "quota": self._pref(uid, "files", "quota"),
            "enabled": self._pref(uid, "core", "enabled") != "false",
            "groups": [g for g in memberships.get(uid, []) if g not in excluded_groups],
            "subadmin_groups": [g for g in admins.get(uid, []) if g not in excluded_groups],
            "overwrite_password": bool(ucfg.get("overwrite_existing_passwords")),
        }
        if ucfg.get("copy_password_hashes") and info.get("password"):
            op["password_hash"] = info["password"]
        op["preferences"] = [[p["appid"], p["configkey"], p["configvalue"]] for p in prefs
                             if p["configvalue"] is not None
                             and _match_app_key(ucfg["preferences"], p["appid"], p["configkey"])]
        if ucfg.get("migrate_account_properties"):
            op["account"] = self.src.account_data(uid)
        if ucfg.get("migrate_avatars"):
            img = self.data.avatar(uid)
            if img:
                op["avatar_b64"] = base64.b64encode(img).decode("ascii")
        return op

    def step_users(self):
        users = self.selected_users()
        memberships = self.src.group_memberships()
        admins = self.src.group_admins()
        todo = [uid for uid in users if self.force or not self.state.user_done(uid, "user")]
        log.info("Users: %d selected, %d to process", len(users), len(todo))

        # SSO users (Entra ID via user_oidc / SAML) are pre-provisioned with their EXACT old
        # user id, so data can be migrated before their first login and the first login
        # lands in the migrated account (provided the provider config yields the same id).
        sso = [uid for uid in todo if users[uid]["backend"] in ("OIDC", "SAML")]
        failed_sso: set[str] = set()
        if sso and self.m["users"].get("provision_sso_users", True):
            log.info("Pre-provisioning %d SSO user(s)", len(sso))
            ops = [{"op": "provision_sso_user", "uid": uid, "backend": users[uid]["backend"],
                    "display_name": users[uid].get("displayname")} for uid in sso]
            for batch in _chunks(ops, 200):
                for op, res in zip(batch, self.tgt.helper(batch)):
                    if not res.get("ok"):
                        failed_sso.add(op["uid"])
                        self.problem(f"user {op['uid']} ({op['backend']}): {res.get('error')}")

        created = 0
        for batch in _chunks([u for u in todo if u not in failed_sso], USER_BATCH):
            ops = [self._user_op(uid, users[uid], memberships, admins) for uid in batch]
            for op, res in zip(ops, self.tgt.helper(ops)):
                uid = op["uid"]
                if not res.get("ok"):
                    hint = ""
                    if users[uid]["backend"] == "LDAP":
                        hint = " (LDAP user: configure LDAP on the target first)"
                    self.problem(f"user {uid}: {res.get('error')}{hint}")
                    continue
                for w in res.get("warnings") or []:
                    log.warning("user %s: %s", uid, w)
                created += 1 if res.get("created") else 0
                if not self.dry_run:
                    self.state.mark_user(uid, "user", created=bool(res.get("created")))
                log.info("user %-30s %s", uid, "created" if res.get("created") else "updated")
        log.info("Users: %d created, %d updated", created, len(todo) - created)

    # ------------------------------------------------------------------ files
    def step_files(self):
        fcfg = self.m["files"]
        if self.src.encryption_enabled() and not fcfg.get("allow_encrypted"):
            self.problem("Source has server-side encryption enabled - files step skipped. "
                         "Run 'occ encryption:decrypt-all' on the old server first.")
            return
        if self.src.uses_object_store():
            self.problem("Source uses primary object storage - files are not in the data directory; "
                         "files step skipped.")
            return

        subdirs = ["files"]
        if fcfg.get("include_versions"):
            subdirs.append("files_versions")
        if fcfg.get("include_trashbin"):
            subdirs.append("files_trashbin")
        method = self.tgt.cfg.get("file_transfer", "tar")

        users = self.selected_users()
        todo = [uid for uid in users if self.force or not self.state.user_done(uid, "files")]
        log.info("Files: %d user(s) to transfer via %s (%s)", len(todo), method, ", ".join(subdirs))
        grand_files = grand_bytes = 0
        for n, uid in enumerate(todo, 1):
            if not self.data.exists(uid):
                log.info("[%d/%d] %s: no data directory on source (never logged in) - skipped", n, len(todo), uid)
                if not self.dry_run:
                    self.state.mark_user(uid, "files", files=0, bytes=0, note="no source data")
                continue
            exists = self.tgt.helper_one({"op": "user_exists", "uid": uid})
            if not exists.get("exists") and not self.dry_run:
                self.problem(f"files {uid}: user does not exist on target - run the users step first")
                continue
            t0 = time.time()
            log.info("[%d/%d] %s: transferring ...", n, len(todo), uid)
            try:
                if method == "rsync":
                    stats = self.tgt.rsync_user_files(uid, self.data.user_dir(uid), subdirs,
                                                      fcfg["skip_patterns"])
                else:
                    stats = self.tgt.stream_user_files(uid, self.data.user_dir(uid), subdirs,
                                                       fcfg["skip_patterns"])
            except TargetError as e:
                self.problem(f"files {uid}: {e}")
                continue
            dt = max(time.time() - t0, 0.001)
            log.info("[%d/%d] %s: %d files, %s in %.0fs (%s/s)%s", n, len(todo), uid, stats["files"],
                     _human(stats["bytes"]), dt, _human(stats["bytes"] / dt),
                     f", {len(stats['errors'])} error(s)" if stats["errors"] else "")
            for err in stats["errors"][:20]:
                log.warning("  %s: %s", uid, err)
            if stats["errors"]:
                self.problem(f"files {uid}: {len(stats['errors'])} file(s) could not be read on the source")

            if fcfg.get("scan_after_copy", True):
                log.info("[%d/%d] %s: occ files:scan ...", n, len(todo), uid)
                try:
                    self.tgt.scan_user(uid)
                except TargetError as e:
                    self.problem(f"files:scan {uid}: {e}")
                    continue
            grand_files += stats["files"]
            grand_bytes += stats["bytes"]
            if not self.dry_run:
                self.state.mark_user(uid, "files", files=stats["files"], bytes=stats["bytes"],
                                     errors=len(stats["errors"]))
        log.info("Files: %d files, %s transferred", grand_files, _human(grand_bytes))

    # ------------------------------------------------------------------ shares
    def step_shares(self):
        scfg = self.m["shares"]
        wanted_types = {SHARE_TYPES[t] for t in scfg["types"] if t in SHARE_TYPES}
        users = set(self.selected_users())
        skipped_by_type: dict[str, int] = {}
        ops: list[dict] = []
        for s in self.src.shares():
            sid = s["id"]
            stype = int(s["share_type"])
            if stype not in wanted_types:
                name = SHARE_TYPE_NAMES.get(stype, str(stype))
                skipped_by_type[name] = skipped_by_type.get(name, 0) + 1
                continue
            if s.get("parent") not in (None, "", 0, "0"):
                continue  # legacy child entries
            if not self.force and self.state.share_done(sid):
                continue
            owner = s["uid_owner"]
            if owner not in users:
                continue
            storage = s.get("storage_id") or ""
            fc_path = s.get("fc_path")
            if fc_path is None:
                self.problem(f"share {sid}: shared file no longer exists on source (orphaned share) - skipped")
                continue
            if storage not in (f"home::{owner}", f"object::user:{owner}") or not fc_path.startswith("files/"):
                self.problem(f"share {sid} by {owner}: item is not in the owner's home storage "
                             f"({storage}) - group folder / external storage shares must be recreated manually")
                continue
            if stype == 0 and s["share_with"] not in users:
                self.problem(f"share {sid}: recipient user '{s['share_with']}' is not being migrated - skipped")
                continue
            ops.append({
                "op": "create_share",
                "source_id": sid,
                "share_type": stype,
                "owner": owner,
                "initiator": s.get("uid_initiator") or owner,
                "path": fc_path[len("files/"):],
                "share_with": s.get("share_with"),
                "permissions": int(s["permissions"]),
                "expiration": s.get("expiration"),
                "token": s.get("token") if scfg.get("keep_link_tokens", True) else None,
                "password": s.get("password"),
                "label": s.get("label"),
                "note": s.get("note"),
                "hide_download": int(s.get("hide_download") or 0),
                "attributes": s.get("attributes"),
                "accepted": s.get("accepted"),
                "stime": s.get("stime"),
                "file_target": s.get("file_target"),
                "suppress_mail": bool(scfg.get("suppress_mail", True)),
            })

        for name, cnt in sorted(skipped_by_type.items()):
            log.info("Shares of type %s not migrated: %d", name, cnt)
        log.info("Shares: %d to create", len(ops))
        created = existed = failed = 0
        for batch in _chunks(ops, SHARE_BATCH):
            for op, res in zip(batch, self.tgt.helper(batch)):
                sid = op["source_id"]
                if not res.get("ok"):
                    failed += 1
                    self.problem(f"share {sid} ({SHARE_TYPE_NAMES[op['share_type']]} '{op['path']}' by "
                                 f"{op['owner']} -> {op.get('share_with') or 'link'}): {res.get('error')}")
                    if not self.dry_run:
                        self.state.mark_share(sid, "failed", res.get("error", ""))
                    continue
                if res.get("created"):
                    created += 1
                    status = "created"
                else:
                    existed += 1
                    status = "exists"
                if not self.dry_run:
                    self.state.mark_share(sid, status)
            if not self.dry_run:
                self.state.save()
        log.info("Shares: %d created, %d already existed, %d failed", created, existed, failed)

    # ------------------------------------------------------------------ calendars
    def step_calendars(self):
        dcfg = self.m["dav"]
        if not dcfg.get("calendars", True):
            return
        skip = set(dcfg.get("skip_calendar_uris") or [])
        users = self.selected_users()
        todo = [uid for uid in users if self.force or not self.state.user_done(uid, "calendars")]
        log.info("Calendars: %d user(s) to process", len(todo))
        for uid in todo:
            tot_imp = tot_fail = tot_skip = 0
            ok = True
            for cal in self.src.calendars(uid):
                if cal["uri"] in skip:
                    continue
                objects = [{"uri": o["uri"], "data": o["calendardata"]} for o in self.src.calendar_objects(int(cal["id"]))]
                props = {"displayname": cal.get("displayname"), "color": cal.get("calendarcolor"),
                         "order": cal.get("calendarorder"), "description": cal.get("description"),
                         "timezone": cal.get("timezone"), "components": cal.get("components"),
                         "transparent": cal.get("transparent")}
                chunks = list(_chunks(objects, DAV_CHUNK)) or [[]]
                for chunk in chunks:
                    res = self.tgt.helper_one({"op": "import_calendar", "uid": uid, "uri": cal["uri"],
                                               "props": props, "objects": chunk})
                    if not res.get("ok"):
                        self.problem(f"calendar {uid}/{cal['uri']}: {res.get('error')}")
                        ok = False
                        break
                    tot_imp += res.get("imported", 0)
                    tot_skip += res.get("skipped", 0)
                    tot_fail += res.get("failed", 0)
                    for err in (res.get("errors") or [])[:5]:
                        log.warning("calendar %s/%s: %s", uid, cal["uri"], err)
                log.info("calendar %s/%s (%s): %d objects", uid, cal["uri"], cal.get("displayname") or "", len(objects))
            if dcfg.get("subscriptions", True):
                for sub in self.src.subscriptions(uid):
                    res = self.tgt.helper_one({"op": "import_subscription", "uid": uid, "uri": sub["uri"], "props": {
                        "source": sub["source"], "displayname": sub.get("displayname"),
                        "color": sub.get("calendarcolor"), "order": sub.get("calendarorder"),
                        "refreshrate": sub.get("refreshrate"), "striptodos": sub.get("striptodos"),
                        "stripalarms": sub.get("stripalarms"), "stripattachments": sub.get("stripattachments")}})
                    if not res.get("ok"):
                        self.problem(f"subscription {uid}/{sub['uri']}: {res.get('error')}")
            if tot_fail:
                self.problem(f"calendars {uid}: {tot_fail} object(s) failed to import")
            log.info("calendars %s: %d imported, %d already present, %d failed", uid, tot_imp, tot_skip, tot_fail)
            if ok and not tot_fail and not self.dry_run:  # failed objects are retried on the next run
                self.state.mark_user(uid, "calendars", imported=tot_imp, skipped=tot_skip, failed=tot_fail)

    # ------------------------------------------------------------------ contacts
    def step_contacts(self):
        dcfg = self.m["dav"]
        if not dcfg.get("contacts", True):
            return
        skip = set(dcfg.get("skip_addressbook_uris") or [])
        users = self.selected_users()
        todo = [uid for uid in users if self.force or not self.state.user_done(uid, "contacts")]
        log.info("Contacts: %d user(s) to process", len(todo))
        for uid in todo:
            tot_imp = tot_fail = tot_skip = 0
            ok = True
            for ab in self.src.addressbooks(uid):
                if ab["uri"] in skip:
                    continue
                cards = [{"uri": c["uri"], "data": c["carddata"]} for c in self.src.cards(int(ab["id"]))]
                props = {"displayname": ab.get("displayname"), "description": ab.get("description")}
                for chunk in list(_chunks(cards, DAV_CHUNK)) or [[]]:
                    res = self.tgt.helper_one({"op": "import_addressbook", "uid": uid, "uri": ab["uri"],
                                               "props": props, "cards": chunk})
                    if not res.get("ok"):
                        self.problem(f"addressbook {uid}/{ab['uri']}: {res.get('error')}")
                        ok = False
                        break
                    tot_imp += res.get("imported", 0)
                    tot_skip += res.get("skipped", 0)
                    tot_fail += res.get("failed", 0)
                    for err in (res.get("errors") or [])[:5]:
                        log.warning("addressbook %s/%s: %s", uid, ab["uri"], err)
            if tot_fail:
                self.problem(f"contacts {uid}: {tot_fail} card(s) failed to import")
            log.info("contacts %s: %d imported, %d already present, %d failed", uid, tot_imp, tot_skip, tot_fail)
            if ok and not tot_fail and not self.dry_run:  # failed cards are retried on the next run
                self.state.mark_user(uid, "contacts", imported=tot_imp, skipped=tot_skip, failed=tot_fail)

    # ================================================================== verify
    def verify(self) -> list[dict]:
        fcfg = self.m["files"]
        dcfg = self.m["dav"]
        skip_cal = set(dcfg.get("skip_calendar_uris") or [])
        skip_ab = set(dcfg.get("skip_addressbook_uris") or [])
        rows = []
        for uid in self.selected_users():
            src_files, src_bytes = self.data.usage(uid, "files", fcfg["skip_patterns"])
            src_cal = sum(sum(1 for _ in self.src.calendar_objects(int(c["id"])))
                          for c in self.src.calendars(uid) if c["uri"] not in skip_cal)
            src_cards = sum(sum(1 for _ in self.src.cards(int(a["id"])))
                            for a in self.src.addressbooks(uid) if a["uri"] not in skip_ab)
            t = self.tgt.helper_one({"op": "user_stats", "uid": uid,
                                     "skip_calendar_uris": sorted(skip_cal),
                                     "skip_addressbook_uris": sorted(skip_ab)})
            row = {"uid": uid, "ok": t.get("ok", False),
                   "src_files": src_files, "tgt_files": t.get("files"),
                   "src_bytes": src_bytes, "tgt_bytes": t.get("bytes"),
                   "src_cal": src_cal, "tgt_cal": t.get("calendar_objects"),
                   "src_cards": src_cards, "tgt_cards": t.get("cards"),
                   "error": t.get("error")}
            row["match"] = bool(row["ok"]
                                and (src_files == 0 or row["tgt_files"] is not None and row["tgt_files"] >= src_files)
                                and (row["tgt_bytes"] or 0) >= src_bytes
                                and (row["tgt_cal"] or 0) >= src_cal
                                and (row["tgt_cards"] or 0) >= src_cards)
            rows.append(row)
        return rows
