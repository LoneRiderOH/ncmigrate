"""Command line interface."""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time

from . import __version__
from .config import load_config
from .migrator import ALL_STEPS, Migrator, _human


def _setup_logging(verbose: bool, logfile: str):
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.DEBUG if verbose else logging.INFO)
    ch.setFormatter(fmt)
    root.addHandler(ch)
    fh = logging.FileHandler(logfile, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root.addHandler(fh)


def _users_arg(v: str | None) -> list[str]:
    return [u.strip() for u in v.split(",") if u.strip()] if v else []


def cmd_inspect(m: Migrator, args) -> int:
    r = m.inspect()
    if args.json:
        print(json.dumps(r, indent=2, default=str))
        return 0
    print()
    print("SOURCE")
    print(f"  Nextcloud version : {r['source_version']}")
    print(f"  Database          : {r['source_db']}")
    print(f"  Data directory    : {r['source_data_dir']}")
    print(f"  Users             : {r['users_total']}  {r['users_by_backend']}")
    print(f"  Groups            : {r['groups_total']}")
    print(f"  Encryption        : {'ENABLED' if r['encryption_enabled'] else 'no'}")
    print(f"  Object storage    : {'YES' if r['object_store'] else 'no'}")
    print(f"  External storages : {r['external_storage_mounts']}")
    print(f"  Group folders     : {r['groupfolders']}")
    print(f"  Shares            : {r['shares_by_type']}")
    print(f"  Enabled apps      : {', '.join(r['enabled_apps'])}")
    sso = r.get("sso") or {}
    if sso.get("oidc_providers") or sso.get("saml_settings"):
        print()
        print("SSO (recreate this EXACTLY on the new server before the users step)")
        for p in sso.get("oidc_providers", []):
            print(f"  OIDC provider id={p.get('id')} identifier='{p.get('identifier')}'")
            print(f"    client_id         : {p.get('client_id')}")
            print(f"    discovery_endpoint: {p.get('discovery_endpoint')}")
            print(f"    scope             : {p.get('scope')}")
            for k, v in sorted(p["settings"].items()):
                print(f"    {k:<30}: {v}")
        for k, v in sorted((sso.get("oidc_global_settings") or {}).items()):
            print(f"  user_oidc {k:<26}: {v}")
        for k, v in sorted((sso.get("saml_settings") or {}).items()):
            print(f"  user_saml {k:<26}: {v}")
    print()
    print(f"  {'USER':30} {'FILES':>10} {'SIZE':>12} {'CALS':>5} {'ABOOKS':>6}")
    for u in r["per_user"]:
        flag = "" if u["has_data_dir"] else "  (no data dir)"
        print(f"  {u['uid'][:30]:30} {u['files']:>10} {_human(u['bytes']):>12} {u['calendars']:>5} "
              f"{u['addressbooks']:>6}{flag}")
    print(f"  {'TOTAL':30} {r['total_files']:>10} {_human(r['total_bytes']):>12}")
    print()
    t = r["target"]
    print("TARGET")
    if t.get("ok"):
        print(f"  Nextcloud version : {t['version']}")
        print(f"  Database          : {t['dbtype']}")
        print(f"  Data directory    : {t['datadirectory']}")
        print(f"  PHP               : {t['php']}")
    else:
        print(f"  NOT REACHABLE: {t.get('error')}")
    if r["warnings"]:
        print()
        print("WARNINGS")
        for w in r["warnings"]:
            print(f"  ! {w}")
    print()
    return 0


def cmd_migrate(m: Migrator, args) -> int:
    steps = ALL_STEPS if not args.steps else [s.strip() for s in args.steps.split(",")]
    bad = [s for s in steps if s not in ALL_STEPS]
    if bad:
        print(f"Unknown step(s): {', '.join(bad)}. Valid: {', '.join(ALL_STEPS)}", file=sys.stderr)
        return 2
    m.migrate(steps)
    return 1 if m.problems else 0


def cmd_verify(m: Migrator, args) -> int:
    rows = m.verify()
    print()
    print(f"{'USER':28} {'FILES src/tgt':>17} {'SIZE src/tgt':>23} {'EVENTS src/tgt':>15} "
          f"{'CARDS src/tgt':>14}  RESULT")
    bad = 0
    for r in rows:
        res = "OK" if r["match"] else ("ERROR " + (r["error"] or "") if not r["ok"] else "MISMATCH")
        bad += 0 if r["match"] else 1
        print(f"{r['uid'][:28]:28} {r['src_files']:>8}/{str(r['tgt_files']):<8} "
              f"{_human(r['src_bytes']):>11}/{_human(r['tgt_bytes'] or 0):<11} "
              f"{r['src_cal']:>7}/{str(r['tgt_cal']):<7} {r['src_cards']:>6}/{str(r['tgt_cards']):<7}  {res}")
    print()
    print(f"{len(rows) - bad} OK, {bad} with differences")
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["uid"])
            w.writeheader()
            w.writerows(rows)
        print(f"Report written to {args.csv}")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ncmigrate",
                                description="Migrate users, data and settings from an old Nextcloud "
                                            "(offline) to a new Nextcloud AIO instance.")
    p.add_argument("-c", "--config", default="config.yaml", help="config file (default: config.yaml)")
    p.add_argument("-v", "--verbose", action="store_true", help="debug output")
    p.add_argument("--log", default=None, help="log file (default: ncmigrate-<timestamp>.log)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    pi = sub.add_parser("inspect", help="analyse the source and test the connection to the target")
    pi.add_argument("--users", help="comma separated list of users")
    pi.add_argument("--json", action="store_true", help="machine readable output")

    pm = sub.add_parser("migrate", help="run migration steps")
    pm.add_argument("--steps", help=f"comma separated subset of: {','.join(ALL_STEPS)} (default: all)")
    pm.add_argument("--users", help="comma separated list of users (default: all / config)")
    pm.add_argument("--dry-run", action="store_true", help="show what would happen, change nothing")
    pm.add_argument("--force", action="store_true", help="re-run steps already marked done in the state file")

    pv = sub.add_parser("verify", help="compare source and target per user")
    pv.add_argument("--users", help="comma separated list of users")
    pv.add_argument("--csv", help="write report to CSV file")

    args = p.parse_args(argv)
    _setup_logging(args.verbose, args.log or time.strftime("ncmigrate-%Y%m%d-%H%M%S.log"))

    cfg = load_config(args.config)
    m = Migrator(cfg, dry_run=getattr(args, "dry_run", False), force=getattr(args, "force", False),
                 only_users=_users_arg(getattr(args, "users", None)))
    try:
        return {"inspect": cmd_inspect, "migrate": cmd_migrate, "verify": cmd_verify}[args.command](m, args)
    except KeyboardInterrupt:
        logging.getLogger(__name__).warning("Interrupted - progress is saved, re-run to resume.")
        return 130
    finally:
        m.close()


if __name__ == "__main__":
    sys.exit(main())
