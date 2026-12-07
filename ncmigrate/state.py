"""Persistent progress tracking so an interrupted migration can be resumed."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from typing import Any


class State:
    def __init__(self, path: str, readonly: bool = False):
        self.path = path
        self.readonly = readonly  # dry runs must never persist progress
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {"steps": {}, "users": {}, "shares": {}}
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                self.data.update(json.load(fh))

    def save(self):
        if self.readonly:
            return
        with self._lock:
            d = os.path.dirname(os.path.abspath(self.path))
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)

    # user-scoped step results
    def user_done(self, uid: str, step: str) -> bool:
        return bool(self.data["users"].get(uid, {}).get(step, {}).get("done"))

    def mark_user(self, uid: str, step: str, done: bool = True, **info):
        entry = self.data["users"].setdefault(uid, {})
        entry[step] = {"done": done, "at": time.strftime("%Y-%m-%d %H:%M:%S"), **info}
        self.save()

    # global step results
    def step_done(self, step: str) -> bool:
        return bool(self.data["steps"].get(step, {}).get("done"))

    def mark_step(self, step: str, done: bool = True, **info):
        self.data["steps"][step] = {"done": done, "at": time.strftime("%Y-%m-%d %H:%M:%S"), **info}
        self.save()

    def share_done(self, share_id: Any) -> bool:
        return self.data["shares"].get(str(share_id), {}).get("status") in ("created", "exists")

    def mark_share(self, share_id: Any, status: str, detail: str = ""):
        self.data["shares"][str(share_id)] = {"status": status, "detail": detail}
        # saved in batches by caller
