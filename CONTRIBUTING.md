# Contributing to ncmigrate

Thanks for helping. ncmigrate is maintained in spare time, so support is best-effort.

## Reporting a bug

Open an issue and include:

1. **Versions:** old Nextcloud version, new Nextcloud version, AIO or not, source
   database (PostgreSQL / MySQL / MariaDB / SQLite), and how users log in (local, LDAP,
   SAML, OIDC).
2. **The command you ran** and the full error message.
3. **The relevant part of the log** (`ncmigrate-<timestamp>.log`).

**Remove private data first.** Logs and `inspect` output contain user names, email
addresses, file paths, domain names and IP addresses. Replace them (for example
`alice@example.com`, `cloud.example.com`). Never post `config.yaml`, `config.php`,
passwords, password hashes, share tokens or certificates/private keys.

## Reporting a successful migration

Also very useful: open an issue titled "Works with: NC xx → yy, <database>, <login type>"
so the "Tested with" table in the README can grow.

## Pull requests

* Keep the principle: **never write to the source**. The target is changed through
  Nextcloud's own APIs (`occ` / the PHP helper); direct SQL on the target only where
  Nextcloud offers no API.
* Every step must stay **idempotent and resumable**: running it twice must not create
  duplicates.
* `--dry-run` must change nothing, including the state file.
* Add or update a test in `tests/` and make sure everything passes:

  ```bash
  python -m venv .venv && .venv/bin/pip install PyYAML pytest
  .venv/bin/python -m pytest tests
  ```

By contributing you agree that your contribution is licensed under the
GNU AGPL-3.0-or-later, the license of this project.
