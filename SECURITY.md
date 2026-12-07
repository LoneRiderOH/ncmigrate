# Security policy

ncmigrate runs with administrator rights on Nextcloud servers and handles password
hashes, share tokens and user data, so security problems matter.

## Reporting a vulnerability

**Don't open a public issue.** Use GitHub's private reporting instead: on the
repository page go to **Security → Report a vulnerability**. Describe the problem, how
to reproduce it and the possible impact. You'll get an answer as soon as possible
(best-effort; this is a volunteer project).

Problems in Nextcloud itself go to Nextcloud's own security program, not here.

## Using ncmigrate safely

* Run it on the new server or a trusted admin machine only.
* `config.yaml`, the log files and `migration-state.json` contain user names, paths
  and server details: keep them private and delete them after the migration.
* Give the tool temporary access only (for example a temporary SSH key or a read-only
  database copy) and remove that access when the migration is finished.
