# ncmigrate: old Nextcloud → Nextcloud AIO migration tool

`ncmigrate` moves **users, passwords, groups, files, shares, calendars, contacts and
server settings** from an old Nextcloud (which can stay switched off and is never
updated) into a fresh **Nextcloud All-in-One** installation.

It is meant for the case where the old server can't be updated without breaking it.
You skip the upgrade chain entirely and copy the data into a clean, current Nextcloud.

> **Use at your own risk.** ncmigrate is free software provided as-is, without warranty
> (see [LICENSE](LICENSE)). It never writes to the old server, but it does write to the
> new one: install the new Nextcloud fresh, run `migrate --dry-run` first, and keep the
> old server until `verify` reports every user as OK.
>
> ncmigrate is an independent community project. It is not affiliated with or endorsed
> by Nextcloud GmbH. "Nextcloud" is a trademark of Nextcloud GmbH.

### Tested with

| Scenario | Status |
|---|---|
| AIO → AIO, Nextcloud 27 → 35, PostgreSQL, Microsoft Entra SAML (`user_saml`), 37 users, 200 GB, 354 shares | Used for a real production migration |
| MySQL/MariaDB and SQLite sources, local users, OIDC (`user_oidc`) users, calendars | Covered by the automated tests, not yet by a real migration |
| LDAP, group folders, external storage, object storage, server-side encryption | Not supported; `inspect` warns about them |

Reports of other successful (or failed) migrations are very welcome: open an issue.

---

## How it works

```
 OLD SERVER (offline, read-only)                 NEW SERVER (Nextcloud AIO)
 ┌──────────────────────────────┐                ┌─────────────────────────────────────┐
 │ config.php ──┐               │                │  nextcloud-aio-nextcloud container  │
 │ database  ───┼─► ncmigrate ──┼── docker exec ─┼─► occ  (config, apps, files:scan)   │
 │ data dir  ───┘   (Python)   │   (or ssh)     │─► ncmigrate_helper.php              │
 └──────────────────────────────┘                │     uses Nextcloud's own APIs:      │
                                                 │     users, groups, CalDAV, CardDAV, │
                                                 │     share manager, avatars          │
                                                 │─► tar stream → /mnt/ncdata/<user>   │
                                                 └─────────────────────────────────────┘
```

* **The source is read directly.** The tool reads the old database (MySQL/MariaDB,
  PostgreSQL or SQLite) and the old data directory. No old PHP or web server is needed,
  and nothing is ever written to the source.
* **The target is written through Nextcloud itself.** A small PHP helper is copied
  into the AIO container and calls Nextcloud's own APIs. The data goes into the new
  version's schema correctly, and the AIO database is never edited by hand. The only
  exceptions are three values Nextcloud has no API for: password hashes, public-link
  tokens and share mount names.
* **Passwords are kept.** Nextcloud password hashes (bcrypt `1|…`, argon2 `3|…`, legacy
  SHA1) are copied unchanged, and current Nextcloud still accepts them. Users log in
  with their old passwords.
* **Runs are resumable and idempotent.** Progress is stored in `migration-state.json`.
  Interrupt it at any point and run it again; finished users and shares are skipped.

## What is migrated

| Area | Details |
|---|---|
| **Settings** | Selected `config.php` keys (mail server, default language/locale/phone region, retention, …) and app config (sharing policy, theming name/colours, password policy, …) through `occ config:import`. The lists are configurable. |
| **Apps** | Report of apps enabled on the old server but missing on the new one. With `apps.mode: install` they are installed and enabled, keeping group restrictions. |
| **Groups** | All groups, including display names. |
| **Users** | Database users with **password hash**, display name, email, quota, enabled/disabled state, group membership, group-admin rights, chosen personal preferences (language, locale, timezone, …), profile fields (phone, address, website, …) and uploaded avatar. |
| **Files** | `files/` (with modification times), optionally `files_versions/` and `files_trashbin/`. After the copy, `occ files:scan` runs per user. |
| **Shares** | User, group, public link and email shares, with permissions, expiry, label, note, "hide download" and share attributes. Public links keep their **token and password**, so old links still work once DNS points to the new server. |
| **Calendars** | All calendars with colour, order, timezone and components, every event and task, and web calendar subscriptions. The birthday calendar is rebuilt by Nextcloud automatically. |
| **Contacts** | All address books and cards. |

### Not migrated (the `inspect` command lists what exists)

* Federated shares, Talk/Deck/Circles shares: recreate them.
* Calendar and address-book *shares* between users: re-share them after migration.
* Team/Group folders (`groupfolders` app): see [Group folders](#group-folders).
* External storage mounts: `occ files_external:export` on the old server isn't possible
  while it's offline, so recreate them in *Administration → External storage*.
* Theming logo and background **images**: re-upload them.
* Logged-in sessions and app passwords: desktop and mobile clients must log in again.
  Their first sync re-checks all files; files keep their modification times, so
  unchanged files aren't transferred again.
* Two-factor secrets (TOTP): users enrol again. Activity history, notifications,
  file comments, tags, Deck boards, Talk conversations, Mail accounts, Notes metadata
  and app-specific data of other apps are also not moved. Notes and Markdown files
  themselves are migrated, because they are ordinary files.
* Data stored in S3/Swift **primary object storage**, or encrypted with server-side
  encryption. `inspect` detects both and the files step refuses to run.

---

## Requirements

* **Nextcloud AIO**, freshly installed and set up (initial admin created). Don't create
  the old users by hand.
* **Python ≥ 3.9** on the machine that runs the tool. The recommended place is the AIO
  host itself.
* Read access to the **old database**: a running DB server, a temporary container, or a
  restored dump (see step 1).
* Read access to the **old data directory**: the old disk mounted, an NFS/SSHFS mount,
  or a copy.
* Docker access on the AIO host, either locally or over SSH with key authentication.

---

## Old AIO → new AIO

When the old server was also Nextcloud AIO, everything lives in Docker volumes with
fixed names, so the tool only needs **one path**:

| Old volume | Contains | Used for |
|---|---|---|
| `nextcloud_aio_nextcloud` | `config/config.php` | DB name/user, instance id, system settings |
| `nextcloud_aio_nextcloud_data` | user files (`/mnt/ncdata` inside the container) | files, avatars |
| `nextcloud_aio_database` | PostgreSQL data files | users, shares, calendars, contacts, … |
| `nextcloud_aio_database_dump` | `*.sql` dump written by AIO on clean shutdown | fallback if the data files are unusable |

If you used a custom `NEXTCLOUD_DATADIR`, the files are in that host directory instead.
Set `source.data_dir` to it.

### A. New AIO on a **different machine** (recommended)

ncmigrate runs on the **new** AIO host. The old machine only serves its volume
directories, read-only.

**A1. Boot the old machine without starting the old Nextcloud.** AIO containers restart
automatically when Docker starts, and nobody should be able to sync or change data. Stop
Docker as soon as the machine is up. The volume directories stay readable without it:
```bash
# on the OLD machine
systemctl disable --now docker.socket docker.service
ls /var/lib/docker/volumes | grep nextcloud_aio_     # volumes are still there
```
If the old machine doesn't boot at all, attach its disk to the new machine and mount it
read-only (`mount -o ro …`) instead.

**A2. Copy the small volumes to the new host.** These hold the config, the database and
the dump:
```bash
# on the NEW AIO host
mkdir -p /srv/old-aio
rsync -aHAX --info=progress2 \
  root@OLD-HOST:/var/lib/docker/volumes/{nextcloud_aio_nextcloud,nextcloud_aio_database,nextcloud_aio_database_dump} \
  /srv/old-aio/
```
`nextcloud_aio_nextcloud` contains the whole Nextcloud installation and is usually a few
hundred MB. You can limit the copy to `nextcloud_aio_nextcloud/_data/config/` if needed.

**A3. Make the user files reachable.** Choose by free disk space on the new host:

* **Enough space for old and new data together** (simplest and fastest, data is local):
  ```bash
  rsync -aHAX --info=progress2 \
    root@OLD-HOST:/var/lib/docker/volumes/nextcloud_aio_nextcloud_data /srv/old-aio/
  ```
  Delete `/srv/old-aio` after a successful verification.
* **Not enough space**: mount the old files read-only over SSH. Nothing is stored twice:
  ```bash
  apt install sshfs
  mkdir -p /mnt/old-ncdata
  sshfs -o ro,reconnect,ServerAliveInterval=15 \
    root@OLD-HOST:/var/lib/docker/volumes/nextcloud_aio_nextcloud_data/_data /mnt/old-ncdata
  ```
  Then add `source.data_dir: /mnt/old-ncdata` to config.yaml.

If the old server used a custom `NEXTCLOUD_DATADIR`, copy or mount that directory instead.

**A4. DNS and the domain.** AIO checks during setup that its domain reaches the new
machine. Because the old server is off anyway, point the DNS record of your **existing**
domain to the new machine *before* installing AIO. With the same domain:
* the Microsoft Entra redirect URI stays valid, with no change in the Entra portal;
* public share links, desktop/mobile clients and CalDAV/CardDAV URLs keep working;
* there is no delta sync to worry about, because the old server is frozen, so a single
  migration pass is final.

Then install the new AIO and set `source.aio.volumes_dir: /srv/old-aio`.

### B. New AIO on the **same machine**
A new AIO would pick up the old `nextcloud_aio_*` volumes and try to start (and update)
the old instance. Move them aside first. On the same filesystem this is instant and
copies nothing. **Make a backup first** (for example AIO's Borg backup).

```bash
# old AIO fully stopped; remove its containers (the data stays in the volumes)
docker rm -f $(docker ps -aq --filter name=nextcloud-aio) 2>/dev/null
mkdir -p /srv/old-aio
for v in $(docker volume ls -q --filter name=nextcloud_aio_); do
  mkdir -p /srv/old-aio/$v
  mv /var/lib/docker/volumes/$v/_data /srv/old-aio/$v/_data
  docker volume rm $v
done
```

Then install the new AIO as usual and set `source.aio.volumes_dir: /srv/old-aio`. The
new data volume needs as much free disk space as the old data uses.

### Start the old database (read-only copy)

```bash
OLD_AIO_VOLUMES=/srv/old-aio scripts/old-aio-db.sh start   # or your volumes path
```

The script reads `PG_VERSION` from the old data files, copies them to
`/srv/ncmigrate-olddb` (**the original is never touched**) and starts the matching
`postgres:<version>-alpine` container on `127.0.0.1:55432`. If the data files are
missing, it restores the SQL dump instead (`MODE=dump`). Remove it at the end with
`scripts/old-aio-db.sh purge`.

### Minimal config.yaml

```yaml
source:
  aio:
    volumes_dir: /srv/old-aio        # or /var/lib/docker/volumes on a different machine
target:
  container: nextcloud-aio-nextcloud
```

Then continue with **step 3** of the runbook below. Read
[Microsoft Entra ID / OpenID Connect](#microsoft-entra-id--openid-connect-user_oidc)
before you run the users step.

---

## Runbook

### 1. Make the old data reachable, read-only

(For an old AIO, use `scripts/old-aio-db.sh` as described above.) Otherwise choose **one** option:

**A. Boot the old server, but only its database.** Don't update anything. Stop the web
server and cron so nothing changes during the migration:
```bash
systemctl stop apache2 nginx php*-fpm cron
systemctl start mariadb    # or postgresql
```
Then mount its data directory on the AIO host (for example with SSHFS) or run ncmigrate
on the old server and set `target.ssh` to reach the AIO host.

**B. Attach the old disk to the new host and start the old database in a throw-away
container.** This is the cleanest option for a dead server. **Work on a copy** of the
database files and use the **same major version** the old server ran:
```bash
cp -a /mnt/olddisk/var/lib/mysql /srv/olddb-copy
docker run -d --name olddb -p 127.0.0.1:3307:3306 \
  -v /srv/olddb-copy:/var/lib/mysql mariadb:10.6
```
Then set `source.db.host: 127.0.0.1` and `source.db.port: 3307` in the config.

**C. Restore an SQL dump** into a temporary MariaDB or PostgreSQL instance in the same way.

### 2. Install Nextcloud AIO

Follow the official AIO instructions and finish setup through the AIO interface. Recommended:
* Set `NEXTCLOUD_DATADIR` to a disk large enough for all user data.
* Enable the same optional containers you need, such as Collabora or Talk. Office and
  Talk are managed by AIO, so the apps step excludes `richdocuments` and `spreed` on purpose.
* Leave the AIO `admin` account alone. If the old server also has a user called `admin`,
  that user's data is merged into it, but its password is **not** overwritten unless you
  set `overwrite_existing_passwords: true`. Use `users.exclude: [admin]` to skip that user.

### 3. Install ncmigrate (on the AIO host)

```bash
cd /opt && git clone <this repo> ncmigrate && cd ncmigrate   # or copy the folder
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
nano config.yaml
```

At minimum, set `source.config_php` and `source.data_dir`, plus any `source.db`
overrides from step 1.

### 4. Inspect

```bash
python -m ncmigrate inspect
```

This shows the source version, users per backend, data size per user, shares per type,
enabled apps, the target version, and **warnings** about encryption, object storage, LDAP,
group folders and external storage. Resolve the warnings before you continue.

### 5. Dry run

```bash
python -m ncmigrate migrate --dry-run
```

This logs every action without changing anything.

### 6. Pilot with one user, then everyone

```bash
python -m ncmigrate migrate --users alice
python -m ncmigrate verify  --users alice
```

Log in as `alice` on the new server and check files, shares, calendar and contacts. Then
run everything:

```bash
python -m ncmigrate migrate                 # all steps, all users
python -m ncmigrate verify --csv verify.csv
```

Steps run in this order: `settings, apps, groups, users, files, shares, calendars, contacts`.
Run a subset with `--steps users,files`. To repeat steps that are already done, add `--force`.

For large migrations, start the command inside `tmux` or `screen`. If the connection drops,
re-run the same command and it continues where it stopped.

### 7. Switch over

1. Point DNS (or the reverse proxy) for the old hostname to the AIO server, using the
   **same domain** so public links and client configurations keep working.
2. Desktop and mobile clients re-authenticate once, because old app passwords and
   sessions are not migrated. Users sign in with their **old password**.
3. CalDAV/CardDAV clients (DAVx⁵, Thunderbird, iOS) keep working after they sign in
   again, because calendar and address-book URIs are preserved.
4. Optional housekeeping on the new server:
   ```bash
   docker exec -u www-data nextcloud-aio-nextcloud php occ dav:sync-birthday-calendar
   docker exec -u www-data nextcloud-aio-nextcloud php occ preview:generate-all  # if preview generator is installed
   ```

### Delta sync / final cut-over

If users kept working on the old server after the first migration, freeze it and then run:
```bash
python -m ncmigrate migrate --steps files,shares,calendars,contacts --force
```
Calendar objects, cards and shares that already exist are skipped, and new ones are
added. Files are copied again: `tar` mode re-sends everything, while `rsync` mode only
sends changes (see below).

---

## Running remotely and choosing a transfer mode

| `target.file_transfer` | Where ncmigrate runs | Notes |
|---|---|---|
| `tar` (default) | AIO host, **or** any machine with `target.ssh: root@aio-host` | Streams a tar archive into the container. Works on Windows too. Modification times are kept. Re-runs copy everything again. |
| `rsync` | AIO host as root, with the old data mounted there | Writes straight into the AIO data volume (`rsync_data_dir`). Re-runs are incremental, so it suits delta syncs. |

---

## Configuration reference

See [config.example.yaml](config.example.yaml) for the common options and
[ncmigrate/config.py](ncmigrate/config.py) (`DEFAULTS`) for every option with its
default. Settings worth knowing:

* `migration.settings.system_keys`: which `config.php` keys are copied. Instance-specific
  keys such as `instanceid`, `secret`, `passwordsalt`, `dbhost`, `trusted_domains`,
  `overwrite*` and `datadirectory` are **never** copied, because they are not on the list.
* `migration.settings.app_keys` / `app_key_blocklist`: `app:key` glob patterns for app config.
* `migration.users.preferences`: `app:key` glob patterns for per-user preferences.
* `migration.pause_activity`: the activity app is disabled during bulk imports so users'
  activity streams aren't flooded with thousands of "event created" entries. It is
  re-enabled afterwards.

---

## Special cases

### Microsoft Entra ID / OpenID Connect (`user_oidc`)

Entra users have **no row in `oc_users`**. The `user_oidc` app keeps them in its own
table, and their Nextcloud user ID is computed from the login token: often a 64-character
hash (when "unique user id" is on) or a claim such as `sub`, `oid` or `email`. The data
directory, shares and calendars all hang off that ID. **The new server must compute the
exact same ID**, or the person's first login creates a new, empty account.

What ncmigrate does:
* `inspect` prints the old provider configuration: identifier, client ID, discovery URL,
  scope and every `provider-<id>-*` setting (uid mapping, unique uid, group mapping, …).
  The client secret is **not** shown, because it is stored encrypted with the old
  instance's secret and can't be reused.
* The users step **pre-creates every Entra user under their old ID** in the new
  `user_oidc` table. It then applies email, quota, groups, preferences and avatar as for
  any other user. No password is involved. Files, shares and calendars can then be
  migrated before anyone logs in.

What you do, **before the users step**:
1. On the new AIO, install **OpenID Connect user backend** (`user_oidc`). The apps step
   deliberately leaves SSO apps alone.
2. Recreate the provider with the **same identifier**, and create providers in the same
   order so the numeric IDs match the `id=` shown by `inspect`. Use the same client ID,
   discovery URL and scope, and copy **every** setting `inspect` lists: unique uid,
   uid/display-name/email/quota/group mapping, group provisioning, and so on. Use the
   admin UI (*Administration → OpenID Connect*) or
   `occ user_oidc:provider <identifier> --clientid=… --clientsecret=… --discoveryuri=…`.
   Run `occ user_oidc:provider --help` for the mapping options of your version.
3. Client secret: copy it from the Entra portal (*App registrations → your app →
   Certificates & secrets*) or create a new one there.
4. Redirect URI: if the new server keeps the **same domain**, nothing changes in Entra.
   If the domain changes, add `https://<new-domain>/apps/user_oidc/code` to the app
   registration's redirect URIs.
5. Also copy the global `user_oidc` settings `inspect` shows, such as
   `allow_multiple_user_backends` (whether the local login form is still offered).

**Pilot check (important):** migrate one Entra user completely
(`migrate --users <their-id>`) and have that person log in on the new server.
* They see their files: the mapping is identical, so migrate everyone else.
* They land in an empty account: the computed ID differs. Run `occ user:list` to find the
  new ID, delete the empty account with `occ user:delete <new-id>`, fix the provider
  settings and try again. **Don't let other users log in until this is right.**

Local accounts (such as AIO's `admin`) are migrated normally and keep their passwords.

### SAML (`user_saml`) and Social Login
* **SAML** (Entra *Enterprise application*): same principle. Install `user_saml`, apply
  the settings shown by `inspect` (especially the UID attribute mapping), then run the
  users step. Users are pre-provisioned with their old IDs.
* **Social Login** (`sociallogin`): these users are normal accounts and are migrated
  normally. Recreate the provider with the **same internal name** so logins map to the
  same accounts.

### LDAP / Active Directory
Configure the LDAP backend on AIO **before** the users step, using the same server,
filters and especially the same *internal username* attribute, so the internal user
IDs stay identical. ncmigrate doesn't create LDAP users. It updates their groups,
preferences and avatars, and migrates their files, shares and calendars. A user who
doesn't exist on the target yet is reported. Run
`occ ldap:check-user --update <uid>` or let LDAP sync first.

### Group folders
1. On the new server, install the *Team folders / Group folders* app and recreate each
   folder with the same name, groups and quota. Note the new folder ID.
2. Copy `<old data>/__groupfolders/<old id>/` to
   `<new data>/__groupfolders/<new id>/` (owner `www-data`).
3. Run `occ groupfolders:scan <new id>`.

### Server-side encryption
Files on disk are encrypted with keys that belong to the old instance. Decrypt on the old
server first (`occ encryption:decrypt-all`), or migrate through WebDAV instead.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Helper fatal error` | Wrong `target.container` or `nextcloud_root`, or AIO isn't running. Check with `docker ps`. |
| `createUser(...) failed` | The user ID contains characters current Nextcloud no longer allows. Rename the user on the source DB copy, or migrate that user by hand. |
| `user … does not exist on target and creation is disabled` | LDAP user: configure LDAP on AIO first. |
| Share failed: `Expiration date is in the past` / `enforced` | The new server's sharing policy is stricter. Relax it for the migration or accept the change. |
| `verify` shows fewer files on target | Look in the log for unreadable files, then re-run `migrate --steps files --users <uid> --force`. |
| User sees no files after migration | Run `docker exec -u www-data nextcloud-aio-nextcloud php occ files:scan <uid>`. |

Each run writes a full debug log to `ncmigrate-<timestamp>.log`.

---

## Development

```bash
python -m venv .venv && .venv/bin/pip install PyYAML pytest
.venv/bin/python -m pytest tests
```

The end-to-end test builds an old Nextcloud with SQLite and a data directory, then runs
every step against a fake target. The fake target records the helper calls and really
extracts the streamed tar archive.

Bug reports and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).
Report security problems privately as described in [SECURITY.md](SECURITY.md).

---

## License

Copyright (C) 2026 Milan Markovski

This program is free software: you can redistribute it and/or modify it under the terms
of the GNU Affero General Public License as published by the Free Software Foundation,
either version 3 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the [GNU Affero General Public License](LICENSE) for more details.
