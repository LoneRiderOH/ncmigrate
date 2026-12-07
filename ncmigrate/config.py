"""Configuration loading and validation."""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from typing import Any

import yaml

from .phpconfig import load_config_php

DEFAULTS: dict[str, Any] = {
    "source": {
        # Old server was Nextcloud AIO: point to the directory holding its Docker
        # volumes (each as <volume>/_data) and config/data/db are derived from it.
        "aio": {
            "volumes_dir": None,           # e.g. /var/lib/docker/volumes or /srv/old-aio
            "db_host": "127.0.0.1",        # temporary DB started by scripts/old-aio-db.sh
            "db_port": 55432,
        },
        "config_php": None,
        "data_dir": None,
        "db": {
            "type": None,          # mysql | pgsql | sqlite3
            "host": None,
            "port": None,
            "socket": None,
            "name": None,
            "user": None,
            "password": None,
            "table_prefix": None,
            "sqlite_path": None,
        },
    },
    "target": {
        "ssh": None,                       # e.g. "root@new-host" to run docker remotely
        "ssh_options": [],
        "docker": "docker",
        "container": "nextcloud-aio-nextcloud",
        "exec_user": "www-data",
        "nextcloud_root": "/var/www/html",
        "php": "php",
        "php_memory_limit": "2G",
        "data_dir": None,                  # autodetected via occ if empty
        "file_transfer": "tar",            # tar | rsync
        "rsync_data_dir": None,            # host path of the AIO data volume (rsync mode)
        "rsync_chown": "33:33",
    },
    "migration": {
        "state_file": "migration-state.json",
        "pause_activity": True,            # disable activity app during bulk imports
        "users": {
            "include": [],                 # empty = all
            "exclude": [],
            "include_disabled": True,
            "copy_password_hashes": True,
            "provision_sso_users": True,   # pre-create Entra/OIDC/SAML users with their old ids
            "overwrite_existing_passwords": False,
            "migrate_avatars": True,
            "migrate_account_properties": True,
            "preferences": [
                "core:lang",
                "core:locale",
                "core:timezone",
                "core:first_day_of_week",
                "files:show_hidden",
                "files:crop_image_previews",
                "files:grid_view",
                "files:show_grid",
                "files_sharing:default_accept",
                "dashboard:layout",
                "theming:*",
                "settings:display_name_changes",
            ],
        },
        "groups": {
            "exclude": [],
        },
        "files": {
            "include_versions": True,
            "include_trashbin": False,
            "scan_after_copy": True,
            "skip_patterns": [".DS_Store", "Thumbs.db", "desktop.ini"],
            "allow_encrypted": False,
        },
        "shares": {
            "types": ["user", "group", "link", "email"],
            "keep_link_tokens": True,
            "suppress_mail": True,
        },
        "dav": {
            "calendars": True,
            "subscriptions": True,
            "contacts": True,
            "skip_calendar_uris": ["contact_birthdays"],
            "skip_addressbook_uris": [],
        },
        "settings": {
            "system_keys": [
                "default_language",
                "default_locale",
                "default_phone_region",
                "force_language",
                "force_locale",
                "defaultapp",
                "knowledgebaseenabled",
                "skeletondirectory",
                "templatedirectory",
                "trashbin_retention_obligation",
                "versions_retention_obligation",
                "activity_expire_days",
                "mail_from_address",
                "mail_domain",
                "mail_smtpmode",
                "mail_smtphost",
                "mail_smtpport",
                "mail_smtpsecure",
                "mail_smtpauth",
                "mail_smtpauthtype",
                "mail_smtpname",
                "mail_smtppassword",
                "mail_sendmailmode",
                "mail_smtptimeout",
                "lost_password_link",
                "allow_user_to_change_display_name",
                "auth.bruteforce.protection.enabled",
                "simpleSignUpLink.shown",
                "share_folder",
            ],
            "app_keys": [
                "core:shareapi_*",
                "core:share_folder",
                "files:default_quota",
                "files:max_chunk_size",
                "theming:*",
                "password_policy:*",
                "sharebymail:*",
                "files_sharing:*",
                "settings:profile_enabled_by_default",
                "dav:sendInvitations",
                "dav:generateBirthdayCalendar",
                "dav:sendEventReminders",
                "activity:*",
            ],
            "app_key_blocklist": [
                "*:installed_version",
                "*:enabled",
                "*:types",
                "*:ocsid",
                "*:last_cron",
                "*:last_check",
                "*:lastcron",
                "*:cachebuster",
                "*:_lastUpdateCheck",
                "theming:logoMime",
                "theming:backgroundMime",
                "theming:logoheaderMime",
                "theming:faviconMime",
                "core:public_files",
                "core:public_webdav",
                "core:vendor",
                "core:instanceid",
                "core:secret",
                "core:oc.integritycheck.checker",
            ],
        },
        "apps": {
            "mode": "report",              # report | install
            "exclude": [
                "richdocuments", "richdocumentscode", "richdocumentscode_arm64",
                "onlyoffice", "documentserver_community", "spreed",
                "files_antivirus", "fulltextsearch", "fulltextsearch_elasticsearch",
                "files_fulltextsearch", "updatenotification", "encryption",
                "user_ldap", "user_saml", "user_oidc", "sociallogin",   # SSO: install + configure by hand
                "twofactor_totp", "nextcloud_announcements",
                "support", "serverinfo", "survey_client",
            ],
        },
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class SourceDB:
    type: str
    host: str | None
    port: int | None
    socket: str | None
    name: str | None
    user: str | None
    password: str | None
    table_prefix: str
    sqlite_path: str | None


@dataclass
class Config:
    raw: dict
    source_db: SourceDB
    source_data_dir: str
    source_php_config: dict = field(default_factory=dict)

    @property
    def target(self) -> dict:
        return self.raw["target"]

    @property
    def migration(self) -> dict:
        return self.raw["migration"]

    @property
    def instance_id(self) -> str | None:
        return self.source_php_config.get("instanceid")


def _split_dbhost(dbhost: str | None, dbtype: str):
    """Split Nextcloud's dbhost ("host", "host:port", "host:/socket", "[::1]:port")."""
    if not dbhost:
        return None, None, None
    host, port, sock = dbhost, None, None
    if host.startswith("["):
        end = host.find("]")
        rest = host[end + 1:]
        host = host[1:end]
        if rest.startswith(":"):
            rest = rest[1:]
            if rest.isdigit():
                port = int(rest)
            else:
                sock = rest
        return host, port, sock
    if ":" in host:
        h, _, rest = host.partition(":")
        host = h
        if rest.isdigit():
            port = int(rest)
        elif rest:
            sock = rest
    if host.startswith("/"):
        sock, host = host, "localhost"
    return host, port, sock


def load_config(path: str) -> Config:
    with open(path, "r", encoding="utf-8") as fh:
        user_cfg = yaml.safe_load(fh) or {}
    raw = _deep_merge(DEFAULTS, user_cfg)

    src = raw["source"]
    db = src["db"]
    aio = src.get("aio") or {}
    if aio.get("volumes_dir"):
        vols = aio["volumes_dir"]
        src["config_php"] = src.get("config_php") or os.path.join(
            vols, "nextcloud_aio_nextcloud", "_data", "config", "config.php")
        # config.php says /mnt/ncdata - the in-container path, useless from outside
        src["data_dir"] = src.get("data_dir") or os.path.join(vols, "nextcloud_aio_nextcloud_data", "_data")
        # config.php says nextcloud-aio-database:5432 - reach the temporary DB instead
        db["host"] = db.get("host") or aio.get("db_host")
        db["port"] = db.get("port") or aio.get("db_port")
        if not os.path.isfile(src["config_php"]):
            raise SystemExit(f"Old AIO config.php not found at {src['config_php']} - "
                             "check source.aio.volumes_dir")

    php_cfg: dict = {}
    if src.get("config_php"):
        php_cfg = load_config_php(src["config_php"])

    dbtype = db.get("type") or php_cfg.get("dbtype")
    if dbtype in ("mariadb",):
        dbtype = "mysql"
    if dbtype in ("sqlite",):
        dbtype = "sqlite3"
    if dbtype not in ("mysql", "pgsql", "sqlite3"):
        raise SystemExit(f"Unsupported or missing source db type: {dbtype!r} "
                         "(set source.db.type or source.config_php)")

    h, p, s = _split_dbhost(php_cfg.get("dbhost"), dbtype)
    data_dir = src.get("data_dir") or php_cfg.get("datadirectory")
    if not data_dir:
        raise SystemExit("Source data directory unknown: set source.data_dir")

    sqlite_path = db.get("sqlite_path")
    if dbtype == "sqlite3" and not sqlite_path:
        sqlite_path = os.path.join(data_dir, f"{php_cfg.get('dbname', 'owncloud')}.db")

    source_db = SourceDB(
        type=dbtype,
        host=db.get("host") or h or "localhost",
        port=int(db["port"]) if db.get("port") else p,
        socket=db.get("socket") or s,
        name=db.get("name") or php_cfg.get("dbname"),
        user=db.get("user") or php_cfg.get("dbuser"),
        password=db.get("password") if db.get("password") is not None else php_cfg.get("dbpassword"),
        table_prefix=db.get("table_prefix") or php_cfg.get("dbtableprefix") or "oc_",
        sqlite_path=sqlite_path,
    )
    return Config(raw=raw, source_db=source_db, source_data_dir=data_dir, source_php_config=php_cfg)
