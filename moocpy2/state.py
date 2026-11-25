"""断点续传：24h 内已完成的账号直接跳过。沿用 .moocpy-state.json。"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

DEFAULT_STATE_FILE = ".moocpy-state.json"
TTL_SECONDS = 24 * 60 * 60
VERSION = 1


@dataclass
class ResumeState:
    finished: Dict[str, float] = field(default_factory=dict)
    path: str = DEFAULT_STATE_FILE

    @staticmethod
    def key(account: Any, base_url: str = "") -> str:
        value = getattr(account, "base_url", "") or base_url
        return f"{value}|{getattr(account, 'username', '')}"

    @classmethod
    def load(cls, path: str = DEFAULT_STATE_FILE) -> "ResumeState":
        state = cls(path=path)
        if not os.path.isfile(path):
            return state
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                payload: Any = json.load(handle)
        except (OSError, ValueError, UnicodeError):
            return state
        if not isinstance(payload, dict):
            return state
        accounts = payload.get("accounts")
        if isinstance(accounts, Mapping):
            for key, value in accounts.items():
                try:
                    stamp = float(value)
                except (TypeError, ValueError):
                    continue
                if stamp > 0:
                    state.finished[str(key)] = stamp
        return state

    def is_done(self, account: Any, base_url: str = "") -> bool:
        stamp = self.finished.get(self.key(account, base_url))
        return stamp is not None and (time.time() - stamp) < TTL_SECONDS

    def mark_done(self, account: Any, base_url: str = "") -> bool:
        key = self.key(account, base_url)
        now = time.time()
        old = self.finished.get(key)
        if old is not None and now - old < TTL_SECONDS:
            return False
        self.finished[key] = now
        return True

    def prune(self) -> int:
        now = time.time()
        expired = [key for key, stamp in self.finished.items() if now - stamp >= TTL_SECONDS]
        for key in expired:
            del self.finished[key]
        return len(expired)

    def save(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path)) or "."
        try:
            mode = os.stat(self.path).st_mode & 0o777
        except OSError:
            mode = 0o644
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": VERSION, "accounts": self.finished},
                    handle,
                    ensure_ascii=False,
                    indent=2,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp, mode)
            except OSError:  # pragma: no cover
                pass
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


__all__ = ["ResumeState", "DEFAULT_STATE_FILE", "TTL_SECONDS"]
