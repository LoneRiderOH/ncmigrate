# Changelog

## 1.0.0 – 2026-12-07

First public release.

* Steps: settings, apps, groups, users (with password hashes, profile, avatar, quota),
  files (tar stream or rsync, with versions), shares (public links keep their URL and
  password), calendars, contacts.
* `inspect`, `migrate` (resumable, `--dry-run`, `--users`, `--steps`) and `verify`.
* Sources: PostgreSQL, MySQL/MariaDB, SQLite; `source.aio` preset for old AIO volumes and
  `scripts/old-aio-db.sh` to start a temporary copy of the old AIO database.
* SSO: users of `user_saml` and `user_oidc` are pre-provisioned under their old IDs;
  `inspect` prints the old SAML/OIDC settings to recreate on the new server.
* Fixed before release: `--dry-run` no longer marks steps as done in the state file.
