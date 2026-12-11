"""Write access to the *new* Nextcloud AIO instance.

Everything goes through ``docker exec`` into the ``nextcloud-aio-nextcloud``
container (optionally over SSH), so the tool can run either directly on the
AIO host or from any machine with SSH access to it.

* ``occ`` is used for things it covers well (config, apps, file scans).
* A PHP helper (``php/ncmigrate_helper.php``) is copied into the container and
  uses Nextcloud's own public APIs for users, groups, avatars, CalDAV/CardDAV
  and shares - no hand-written SQL against the AIO database schema except for
  the few columns Nextcloud offers no API for (password hash, share token).
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import shlex
import stat
import subprocess
import tarfile
import tempfile
from importlib import resources
from typing import Any, Iterable

log = logging.getLogger(__name__)

HELPER_REMOTE_PATH = "/tmp/ncmigrate_helper.php"
RESULT_MARKER = "NCMIGRATE-RESULT:"

# Helper operations that only read - allowed during --dry-run
READ_ONLY_OPS = {"ping", "user_exists", "user_stats", "list_users", "list_groups"}


class TargetError(RuntimeError):
    pass


class Target:
    def __init__(self, cfg: dict, dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        self._data_dir: str | None = cfg.get("data_dir")
        self._helper_installed = False

    # ------------------------------------------------------------------ command plumbing
    def _docker_cmd(self, cmd: list[str], interactive: bool, user: str | None = None) -> list[str]:
        full = [self.cfg["docker"], "exec"]
        if interactive:
            full.append("-i")
        full += ["--user", user or self.cfg["exec_user"], "--workdir", self.cfg["nextcloud_root"],
                 self.cfg["container"]]
        full += cmd
        if self.cfg.get("ssh"):
            return ["ssh", *self.cfg.get("ssh_options", []), self.cfg["ssh"], shlex.join(full)]
        return full

    def run(self, cmd: list[str], input: bytes | None = None, check: bool = True,
            timeout: int | None = None) -> subprocess.CompletedProcess:
        full = self._docker_cmd(cmd, interactive=input is not None)
        log.debug("exec: %s", " ".join(shlex.quote(c) for c in full))
        proc = subprocess.run(full, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
        if check and proc.returncode != 0:
            raise TargetError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
                              f"{proc.stderr.decode(errors='replace')}{proc.stdout.decode(errors='replace')}")
        return proc

    def occ(self, *args: str, check: bool = True, write: bool = True) -> str:
        if write and self.dry_run:
            log.info("[dry-run] occ %s", " ".join(shlex.quote(a) for a in args))
            return ""
        proc = self.run([self.cfg["php"], "occ", "--no-interaction", "--no-ansi", *args], check=check)
        return proc.stdout.decode("utf-8", errors="replace")

    def occ_stdin(self, data: bytes, *args: str) -> str:
        """Run a writing occ command that reads from stdin (e.g. config:import)."""
        if self.dry_run:
            log.info("[dry-run] occ %s  (<%d bytes on stdin)", " ".join(args), len(data))
            return ""
        proc = self.run([self.cfg["php"], "occ", "--no-ansi", *args], input=data)
        return proc.stdout.decode("utf-8", errors="replace")

    def occ_json(self, *args: str) -> Any:
        out = self.occ(*args, "--output=json", write=False)
        return json.loads(out) if out.strip() else None

    # ------------------------------------------------------------------ info
    def data_dir(self) -> str:
        if not self._data_dir:
            self._data_dir = self.occ("config:system:get", "datadirectory", write=False).strip()
            if not self._data_dir:
                raise TargetError("Could not determine target datadirectory")
        return self._data_dir

    def status(self) -> dict:
        return self.occ_json("status") or {}

    # ------------------------------------------------------------------ PHP helper
    def install_helper(self):
        if self._helper_installed:
            return
        code = resources.files("ncmigrate").joinpath("php/ncmigrate_helper.php").read_bytes()
        self.run(["sh", "-c", f"cat > {HELPER_REMOTE_PATH}"], input=code)
        self._helper_installed = True

    def helper(self, ops: list[dict]) -> list[dict]:
        """Execute a batch of helper operations. Returns one result dict per op."""
        if not ops:
            return []
        if self.dry_run:
            results: list[dict | None] = [None] * len(ops)
            ro = [(i, op) for i, op in enumerate(ops) if op["op"] in READ_ONLY_OPS]
            for i, op in enumerate(ops):
                if op["op"] not in READ_ONLY_OPS:
                    log.info("[dry-run] helper %s %s", op["op"], _summarize(op))
                    results[i] = {"ok": True, "dry_run": True}
            if ro:
                for (i, _), res in zip(ro, self._helper_exec([op for _, op in ro])):
                    results[i] = res
            return results  # type: ignore[return-value]
        return self._helper_exec(ops)

    def _helper_exec(self, ops: list[dict]) -> list[dict]:
        self.install_helper()
        payload = json.dumps({"ops": ops}).encode("utf-8")
        proc = self.run([self.cfg["php"], "-d", f"memory_limit={self.cfg['php_memory_limit']}",
                         HELPER_REMOTE_PATH, self.cfg["nextcloud_root"]], input=payload, check=False)
        out = proc.stdout.decode("utf-8", errors="replace")
        for line in reversed(out.splitlines()):
            if line.startswith(RESULT_MARKER):
                data = json.loads(line[len(RESULT_MARKER):])
                if "fatal" in data:
                    raise TargetError(f"Helper fatal error: {data['fatal']}")
                if len(data["results"]) != len(ops):
                    raise TargetError(f"Helper returned {len(data['results'])} result(s) for {len(ops)} op(s)")
                return data["results"]
        raise TargetError("Helper produced no result (exit %s)\nSTDOUT:\n%s\nSTDERR:\n%s"
                          % (proc.returncode, out[-4000:], proc.stderr.decode(errors="replace")[-4000:]))

    def helper_one(self, op: dict) -> dict:
        return self.helper([op])[0]

    # ------------------------------------------------------------------ files
    def stream_user_files(self, uid: str, src_user_dir: str, subdirs: Iterable[str],
                          skip_patterns: Iterable[str]) -> dict:
        """Stream <src_user_dir>/<subdir> into <target datadir>/<uid>/ as a tar archive.

        Uses Python's tarfile on the sending side (works on Windows and Linux)
        and the container's ``tar`` on the receiving side. Preserves mtimes.
        """
        skip_patterns = list(skip_patterns)
        stats = {"files": 0, "dirs": 0, "bytes": 0, "skipped": 0, "errors": []}
        dest = f"{self.data_dir().rstrip('/')}/{uid}"
        if self.dry_run:
            for sub in subdirs:
                for _, _, files in os.walk(os.path.join(src_user_dir, sub)):
                    stats["files"] += len(files)
            log.info("[dry-run] would stream %d files into %s", stats["files"], dest)
            return stats

        # Make files owned by whichever uid the container user has (avoids chown errors)
        ids = self.run(["sh", "-c", "id -u; id -g"]).stdout.decode().split()
        tuid, tgid = int(ids[0]), int(ids[1])

        remote = ("set -e; mkdir -p \"$1\"; cd \"$1\"; tar -x -f -")
        full = self._docker_cmd(["sh", "-c", remote, "sh", dest], interactive=True)
        log.debug("exec: %s", " ".join(shlex.quote(c) for c in full))
        # stderr goes to a temp file (not a pipe) so a chatty receiver can never deadlock us
        errfile = tempfile.TemporaryFile()
        proc = subprocess.Popen(full, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errfile)

        def _filter(ti: tarfile.TarInfo) -> tarfile.TarInfo:
            ti.uid, ti.gid, ti.uname, ti.gname = tuid, tgid, "", ""
            if ti.isdir():
                ti.mode = (ti.mode | 0o750) & 0o777
            else:
                ti.mode = (ti.mode | 0o640) & 0o777
            return ti

        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.GNU_FORMAT,
                              encoding="utf-8", errors="surrogateescape") as tar:
                for sub in subdirs:
                    base = os.path.join(src_user_dir, sub)
                    if not os.path.isdir(base):
                        continue
                    for dirpath, dirnames, filenames in os.walk(base):
                        dirnames.sort()
                        rel_dir = os.path.relpath(dirpath, src_user_dir).replace(os.sep, "/")
                        try:
                            tar.add(dirpath, arcname=rel_dir, recursive=False, filter=_filter)
                            stats["dirs"] += 1
                        except OSError as e:
                            stats["errors"].append(f"{rel_dir}: {e}")
                        for fname in sorted(filenames):
                            if any(fnmatch.fnmatch(fname, p) for p in skip_patterns):
                                stats["skipped"] += 1
                                continue
                            path = os.path.join(dirpath, fname)
                            try:
                                st = os.lstat(path)
                            except OSError as e:
                                stats["errors"].append(f"{rel_dir}/{fname}: {e}")
                                continue
                            if not stat.S_ISREG(st.st_mode):
                                stats["skipped"] += 1   # symlinks, sockets, ... are not valid in Nextcloud
                                continue
                            try:
                                tar.add(path, arcname=f"{rel_dir}/{fname}", recursive=False, filter=_filter)
                                stats["files"] += 1
                                stats["bytes"] += st.st_size
                            except OSError as e:
                                stats["errors"].append(f"{rel_dir}/{fname}: {e}")
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
        proc.wait()
        errfile.seek(0)
        err = errfile.read()
        errfile.close()
        if proc.returncode != 0:
            raise TargetError(f"tar extraction for {uid} failed ({proc.returncode}): "
                              f"{err.decode(errors='replace')[-2000:]}")
        return stats

    def rsync_user_files(self, uid: str, src_user_dir: str, subdirs: Iterable[str],
                         skip_patterns: Iterable[str]) -> dict:
        """Local rsync into the AIO data volume on the host (tool must run on the AIO host as root)."""
        dest_root = self.cfg.get("rsync_data_dir")
        if not dest_root:
            raise TargetError("target.rsync_data_dir must be set when file_transfer=rsync")
        stats = {"files": 0, "dirs": 0, "bytes": 0, "skipped": 0, "errors": []}
        for sub in subdirs:
            src = os.path.join(src_user_dir, sub)
            if not os.path.isdir(src):
                continue
            dest = os.path.join(dest_root, uid, sub)
            cmd = ["rsync", "-a", "--no-links", "--stats", f"--chown={self.cfg['rsync_chown']}",
                   "--mkpath"]
            cmd += [f"--exclude={p}" for p in skip_patterns]
            cmd += [src.rstrip("/") + "/", dest.rstrip("/") + "/"]
            if self.dry_run:
                cmd.insert(1, "--dry-run")
            log.debug("exec: %s", " ".join(shlex.quote(c) for c in cmd))
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if proc.returncode not in (0, 24):  # 24 = files vanished during transfer
                raise TargetError(f"rsync failed for {uid}/{sub}: {proc.stderr[-2000:]}")
            for line in proc.stdout.splitlines():
                if line.startswith("Number of regular files transferred:"):
                    stats["files"] += int(line.split(":")[1].strip().replace(",", ""))
                elif line.startswith("Total transferred file size:"):
                    stats["bytes"] += int(line.split(":")[1].split()[0].replace(",", ""))
        if not self.dry_run and hasattr(os, "chown"):
            # --mkpath creates the parent <uid>/ directory as root; Nextcloud must own it
            owner, _, group = self.cfg["rsync_chown"].partition(":")
            os.chown(os.path.join(dest_root, uid), int(owner), int(group or owner))
        return stats

    def scan_user(self, uid: str):
        if self.dry_run:
            log.info("[dry-run] occ files:scan %s", uid)
            return
        self.occ("files:scan", "--", uid)


# Never written to logs: secrets (password/share hashes, link tokens) and bulky payloads
_SUMMARY_SKIP = {"op", "data_b64", "objects", "cards", "password_hash", "password", "token", "avatar_b64"}


def _summarize(op: dict) -> str:
    keep = {k: v for k, v in op.items() if k not in _SUMMARY_SKIP}
    s = json.dumps(keep, ensure_ascii=False)
    return s if len(s) < 300 else s[:297] + "..."
