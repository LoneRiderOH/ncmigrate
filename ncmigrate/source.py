"""Read-only access to the *old* Nextcloud instance (database + data directory).

The old server does not need to be running: only its database server (or a
restored dump of it) and a copy/mount of its data directory are required.
Nothing in this module ever writes to the source.
"""
from __future__ import annotations

import datetime
import decimal
import json
import logging
import os
from typing import Any, Iterable, Iterator

from .config import Config, SourceDB

log = logging.getLogger(__name__)


def _to_text(v: Any) -> Any:
    if isinstance(v, memoryview):
        v = v.tobytes()
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", errors="replace")
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat(sep=" ") if isinstance(v, datetime.datetime) else v.isoformat()
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    return v


class SourceDatabase:
    def __init__(self, cfg: SourceDB):
        self.cfg = cfg
        self.prefix = cfg.table_prefix
        self._conn = self._connect()
        self._columns_cache: dict[str, set[str]] = {}
        self._table_cache: dict[str, bool] = {}

    # ------------------------------------------------------------------ connection
    def _connect(self):
        c = self.cfg
        if c.type == "mysql":
            import pymysql
            kwargs = dict(user=c.user, password=c.password or "", database=c.name,
                          charset="utf8mb4", cursorclass=pymysql.cursors.Cursor,
                          read_timeout=3600)
            if c.socket:
                kwargs["unix_socket"] = c.socket
            else:
                kwargs["host"] = c.host
                kwargs["port"] = c.port or 3306
            return pymysql.connect(**kwargs)
        if c.type == "pgsql":
            import psycopg2
            kwargs = dict(dbname=c.name, user=c.user, password=c.password)
            if c.socket:
                # libpq expects the socket *directory*
                sock = c.socket
                kwargs["host"] = os.path.dirname(sock) if ".s.PGSQL." in sock else sock
            else:
                kwargs["host"] = c.host
                kwargs["port"] = c.port or 5432
            conn = psycopg2.connect(**kwargs)
            conn.set_session(readonly=True, autocommit=True)
            return conn
        if c.type == "sqlite3":
            import sqlite3
            if not c.sqlite_path or not os.path.exists(c.sqlite_path):
                raise SystemExit(f"SQLite database not found: {c.sqlite_path}")
            return sqlite3.connect(f"file:{c.sqlite_path}?mode=ro", uri=True)
        raise ValueError(c.type)

    def close(self):
        try:
            self._conn.close()
        except Exception:  # pragma: no cover
            pass

    def _prepare(self, sql: str, params: Iterable[Any]):
        sql = sql.replace("{p}", self.prefix)
        params = tuple(params)
        if self.cfg.type in ("mysql", "pgsql"):
            if not params:
                return sql, None
            sql = sql.replace("%", "%%").replace("?", "%s")
        return sql, params

    def _execute(self, cur, sql: str, params: Iterable[Any]):
        sql, params = self._prepare(sql, params)
        if params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        cur = self._conn.cursor()
        try:
            self._execute(cur, sql, params)
            cols = [d[0] for d in cur.description] if cur.description else []
            return [{k: _to_text(v) for k, v in zip(cols, row)} for row in cur.fetchall()]
        finally:
            cur.close()

    def iter_query(self, sql: str, params: Iterable[Any] = (), batch: int = 500) -> Iterator[dict]:
        # A separate cursor keeps streaming independent from other queries.
        cur = self._conn.cursor()
        try:
            self._execute(cur, sql, params)
            cols = [d[0] for d in cur.description]
            while True:
                rows = cur.fetchmany(batch)
                if not rows:
                    break
                for row in rows:
                    yield {k: _to_text(v) for k, v in zip(cols, row)}
        finally:
            cur.close()

    def table_exists(self, table: str) -> bool:
        if table not in self._table_cache:
            try:
                self.query(f"SELECT 1 FROM {{p}}{table} WHERE 1=0")
                self._table_cache[table] = True
            except Exception:
                self._table_cache[table] = False
        return self._table_cache[table]

    def columns(self, table: str) -> set[str]:
        if table not in self._columns_cache:
            cur = self._conn.cursor()
            try:
                self._execute(cur, f"SELECT * FROM {{p}}{table} WHERE 1=0", ())
                self._columns_cache[table] = {d[0].lower() for d in cur.description}
            finally:
                cur.close()
        return self._columns_cache[table]

    # ------------------------------------------------------------------ instance
    def app_value(self, app: str, key: str, default: str | None = None) -> str | None:
        rows = self.query("SELECT configvalue FROM {p}appconfig WHERE appid = ? AND configkey = ?", (app, key))
        return rows[0]["configvalue"] if rows else default

    def version(self) -> str | None:
        return self.app_value("core", "installedversion")

    def appconfig(self) -> list[dict]:
        return self.query("SELECT appid, configkey, configvalue FROM {p}appconfig ORDER BY appid, configkey")

    def enabled_apps(self) -> dict[str, str]:
        """app id -> 'yes' or a JSON list of groups (group-restricted apps)."""
        rows = self.query("SELECT appid, configvalue FROM {p}appconfig WHERE configkey = 'enabled'")
        return {r["appid"]: r["configvalue"] for r in rows if r["configvalue"] and r["configvalue"] != "no"}

    def encryption_enabled(self) -> bool:
        return (self.app_value("core", "encryption_enabled", "no") or "no") == "yes"

    # ------------------------------------------------------------------ users/groups
    def db_users(self) -> list[dict]:
        cols = self.columns("users")
        dn = "displayname" if "displayname" in cols else "NULL AS displayname"
        return self.query(f"SELECT uid, {dn}, password FROM {{p}}users ORDER BY uid")

    def ldap_users(self) -> list[str]:
        if not self.table_exists("ldap_user_mapping"):
            return []
        return [r["owncloud_name"] for r in self.query("SELECT owncloud_name FROM {p}ldap_user_mapping")]

    def sso_users(self) -> dict[str, dict]:
        """Users that log in via SSO and are NOT in oc_users.

        * user_oidc  (OpenID Connect - e.g. Microsoft Entra ID)  -> table user_oidc
        * user_saml  (SAML - e.g. Entra ID enterprise app)        -> table user_saml_users
        Social Login (sociallogin) users are regular oc_users rows and need nothing special.
        """
        out: dict[str, dict] = {}
        if self.table_exists("user_oidc"):
            cols = self.columns("user_oidc")
            dn = "display_name" if "display_name" in cols else "NULL AS display_name"
            for r in self.query(f"SELECT user_id, {dn} FROM {{p}}user_oidc"):
                out[r["user_id"]] = {"displayname": r["display_name"], "backend": "OIDC"}
        if self.table_exists("user_saml_users"):
            cols = self.columns("user_saml_users")
            dn = "displayname" if "displayname" in cols else "NULL AS displayname"
            for r in self.query(f"SELECT uid, {dn} FROM {{p}}user_saml_users"):
                out.setdefault(r["uid"], {"displayname": r["displayname"], "backend": "SAML"})
        return out

    def oidc_providers(self) -> list[dict]:
        if not self.table_exists("user_oidc_providers"):
            return []
        cols = self.columns("user_oidc_providers")
        sel = [c for c in ("id", "identifier", "client_id", "discovery_endpoint", "scope",
                           "end_session_endpoint") if c in cols]
        return self.query(f"SELECT {', '.join(sel)} FROM {{p}}user_oidc_providers ORDER BY id")

    def saml_configurations(self) -> list[dict]:
        """user_saml >= 5 keeps IdP settings in their own table (one row per IdP)."""
        if not self.table_exists("user_saml_configurations"):
            return []
        out = []
        for r in self.query("SELECT id, name, configuration FROM {p}user_saml_configurations ORDER BY id"):
            try:
                cfg = json.loads(r["configuration"]) if r["configuration"] else {}
            except ValueError:
                cfg = {}
            out.append({"id": r["id"], "name": r["name"], "configuration": cfg})
        return out

    def app_settings(self, app: str) -> dict[str, str]:
        return {r["configkey"]: r["configvalue"] for r in
                self.query("SELECT configkey, configvalue FROM {p}appconfig WHERE appid = ?", (app,))}

    def groups(self) -> list[dict]:
        cols = self.columns("groups")
        dn = "displayname" if "displayname" in cols else "gid AS displayname"
        return self.query(f"SELECT gid, {dn} FROM {{p}}groups ORDER BY gid")

    def group_memberships(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for r in self.query("SELECT gid, uid FROM {p}group_user"):
            out.setdefault(r["uid"], []).append(r["gid"])
        return out

    def group_admins(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        if not self.table_exists("group_admin"):
            return out
        for r in self.query("SELECT gid, uid FROM {p}group_admin"):
            out.setdefault(r["uid"], []).append(r["gid"])
        return out

    def preferences(self, uid: str) -> list[dict]:
        return self.query("SELECT appid, configkey, configvalue FROM {p}preferences WHERE userid = ?", (uid,))

    def account_data(self, uid: str) -> dict:
        if not self.table_exists("accounts"):
            return {}
        rows = self.query("SELECT data FROM {p}accounts WHERE uid = ?", (uid,))
        if not rows or not rows[0]["data"]:
            return {}
        try:
            return json.loads(rows[0]["data"])
        except ValueError:
            return {}

    # ------------------------------------------------------------------ storage
    def storages(self) -> list[dict]:
        return self.query("SELECT numeric_id, id FROM {p}storages")

    def uses_object_store(self) -> bool:
        return any(s["id"].startswith("object::") for s in self.storages())

    def external_mounts_count(self) -> int:
        if not self.table_exists("external_mounts"):
            return 0
        return int(self.query("SELECT COUNT(*) AS c FROM {p}external_mounts")[0]["c"])

    def groupfolders_count(self) -> int:
        if not self.table_exists("group_folders"):
            return 0
        return int(self.query("SELECT COUNT(*) AS c FROM {p}group_folders")[0]["c"])

    # ------------------------------------------------------------------ shares
    def shares(self) -> list[dict]:
        """All shares joined with the path of the shared item inside its storage."""
        cols = self.columns("share")
        opt = []
        for c in ("label", "note", "hide_download", "accepted", "attributes", "password_by_talk",
                  "mail_send", "expiration", "token", "password", "file_target", "stime", "parent"):
            opt.append(f"s.{c}" if c in cols else f"NULL AS {c}")
        sql = f"""
            SELECT s.id, s.share_type, s.share_with, s.uid_owner, s.uid_initiator, s.item_type,
                   s.file_source, s.permissions, {', '.join(opt)},
                   fc.path AS fc_path, st.id AS storage_id
            FROM {{p}}share s
            LEFT JOIN {{p}}filecache fc ON fc.fileid = s.file_source
            LEFT JOIN {{p}}storages st ON st.numeric_id = fc.storage
            ORDER BY s.id
        """
        return self.query(sql)

    def dav_shares_count(self) -> int:
        if not self.table_exists("dav_shares"):
            return 0
        return int(self.query("SELECT COUNT(*) AS c FROM {p}dav_shares")[0]["c"])

    # ------------------------------------------------------------------ calendars
    def calendars(self, uid: str) -> list[dict]:
        if not self.table_exists("calendars"):
            return []
        cols = self.columns("calendars")
        where = "principaluri = ?"
        if "deleted_at" in cols:
            where += " AND deleted_at IS NULL"
        sel = ["id", "uri", "displayname", "calendarcolor", "calendarorder", "description",
               "timezone", "components", "transparent"]
        sel = [c if c in cols else f"NULL AS {c}" for c in sel]
        return self.query(f"SELECT {', '.join(sel)} FROM {{p}}calendars WHERE {where} ORDER BY id",
                          (f"principals/users/{uid}",))

    def calendar_objects(self, calendar_id: int) -> Iterator[dict]:
        cols = self.columns("calendarobjects")
        where = "calendarid = ?"
        if "calendartype" in cols:
            where += " AND calendartype = 0"
        if "deleted_at" in cols:
            where += " AND deleted_at IS NULL"
        return self.iter_query(f"SELECT uri, calendardata FROM {{p}}calendarobjects WHERE {where} ORDER BY id",
                               (calendar_id,))

    def subscriptions(self, uid: str) -> list[dict]:
        if not self.table_exists("calendarsubscriptions"):
            return []
        return self.query("SELECT uri, displayname, source, calendarcolor, calendarorder, refreshrate, "
                          "striptodos, stripalarms, stripattachments FROM {p}calendarsubscriptions "
                          "WHERE principaluri = ?", (f"principals/users/{uid}",))

    def addressbooks(self, uid: str) -> list[dict]:
        if not self.table_exists("addressbooks"):
            return []
        return self.query("SELECT id, uri, displayname, description FROM {p}addressbooks "
                          "WHERE principaluri = ? ORDER BY id", (f"principals/users/{uid}",))

    def cards(self, addressbook_id: int) -> Iterator[dict]:
        return self.iter_query("SELECT uri, carddata FROM {p}cards WHERE addressbookid = ? ORDER BY id",
                               (addressbook_id,))

    def count_calendar_objects(self, uid: str) -> int:
        return sum(sum(1 for _ in self.calendar_objects(int(c["id"]))) for c in self.calendars(uid))

    def count_cards(self, uid: str) -> int:
        return sum(sum(1 for _ in self.cards(int(a["id"]))) for a in self.addressbooks(uid))


class SourceData:
    """Access to the old data directory."""

    def __init__(self, cfg: Config):
        self.root = cfg.source_data_dir
        self.instance_id = cfg.instance_id

    def user_dir(self, uid: str) -> str:
        return os.path.join(self.root, uid)

    def exists(self, uid: str) -> bool:
        return os.path.isdir(os.path.join(self.root, uid, "files"))

    def avatar(self, uid: str) -> bytes | None:
        """Return a user-uploaded avatar image (generated placeholder avatars are skipped)."""
        candidates = []
        if self.instance_id:
            d = os.path.join(self.root, f"appdata_{self.instance_id}", "avatar", uid)
            if os.path.isdir(d) and not os.path.exists(os.path.join(d, "generated")):
                candidates += [os.path.join(d, f"avatar.{ext}") for ext in ("png", "jpg", "jpeg")]
        legacy = os.path.join(self.root, uid)
        candidates += [os.path.join(legacy, f"avatar.{ext}") for ext in ("png", "jpg")]
        for c in candidates:
            if os.path.isfile(c):
                with open(c, "rb") as fh:
                    return fh.read()
        return None

    def usage(self, uid: str, subdir: str = "files", skip: Iterable[str] = ()) -> tuple[int, int]:
        """(file_count, total_bytes) under <uid>/<subdir>."""
        skip = set(skip)
        count = size = 0
        base = os.path.join(self.root, uid, subdir)
        for dirpath, dirnames, filenames in os.walk(base):
            for f in filenames:
                if f in skip:
                    continue
                try:
                    size += os.lstat(os.path.join(dirpath, f)).st_size
                    count += 1
                except OSError:
                    pass
        return count, size
