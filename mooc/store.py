"""单一 JSON 数据存储。

面向个人、每平台一个账号、串行执行：不需要数据库，也不需要并发锁。
一个文件管账号、断点进度、运行历史，原子写入（tmp + replace）避免写坏，
是本场景的最优解。

数据结构：
{
  "version": 1,
  "accounts": {
     "yinghua": {"username": "...", "password": "...", "name": "...",
                 "base_url": "...", "school_id": 0, ...options}
  },
  "progress": {"<platform>|<node_id>": 1750000000.0},
  "runs": [ {"id": 1, "platform": "yinghua", "started_at": ..., ...} ],
  "results": [ {"run_id": 1, "platform": ..., "username": ...,
                "status": ..., "message": ..., "stats": {...}} ]
}
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from typing import Any, Dict, List, Optional

from .config import DATA_FILE, RESUME_TTL_SECONDS
from .models import Account, RunRecord

VERSION = 1


class Store:
    """单文件存储，串行使用（非线程安全，也不需要）。"""

    def __init__(self, path: str = DATA_FILE) -> None:
        self.path = path
        self.data: Dict[str, Any] = {
            "version": VERSION,
            "accounts": {},
            "progress": {},
            "runs": [],
            "results": [],
        }
        self._load_error: str = ""
        self.load()

    # ------------------------------------------------------------------ #
    # 读写
    # ------------------------------------------------------------------ #
    def load(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8-sig") as handle:
                payload: Any = json.load(handle)
        except (OSError, ValueError, UnicodeError) as exc:
            # 损坏文件先备份再重置，避免下次 save() 静默清空账号与进度
            backup = self.path + ".corrupt-" + str(int(time.time()))
            try:
                shutil.copy2(self.path, backup)
            except OSError:
                backup = "(备份失败)"
            self._load_error = f"数据文件损坏（已备份到 {backup}）: {exc}"
            return
        if not isinstance(payload, dict):
            self._load_error = "数据文件结构异常（顶层不是对象），已忽略"
            return
        expected = {"accounts": dict, "progress": dict, "runs": list, "results": list}
        for key, kind in expected.items():
            value = payload.get(key)
            if isinstance(value, kind):
                self.data[key] = value
            elif value is not None:
                self._load_error = f"数据字段 {key} 类型异常，已按空值处理"

    def save(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path)) or "."
        # 数据文件含明文密码，新建时收紧权限（已存在则沿用其权限）
        mode = 0o600
        try:
            mode = os.stat(self.path).st_mode & 0o777
        except OSError:
            pass
        fd, tmp = tempfile.mkstemp(prefix=".mooc-data-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------ #
    # 账号（每平台一个）
    # ------------------------------------------------------------------ #
    def get_account(self, platform: str) -> Optional[Dict[str, Any]]:
        value = self.data["accounts"].get(platform)
        return dict(value) if isinstance(value, dict) else None

    def all_accounts(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in self.data["accounts"].items() if isinstance(v, dict)}

    def set_account(self, platform: str, account: Account, options: Optional[Dict[str, Any]] = None) -> None:
        record: Dict[str, Any] = {
            "username": account.username,
            "password": account.password,
            "name": account.name,
        }
        if options:
            record.update(options)
        self.data["accounts"][platform] = record
        self.save()

    def remove_account(self, platform: str) -> bool:
        if platform in self.data["accounts"]:
            del self.data["accounts"][platform]
            self.save()
            return True
        return False

    # ------------------------------------------------------------------ #
    # 断点进度（节点级，TTL 内视为已完成）
    # ------------------------------------------------------------------ #
    @staticmethod
    def progress_key(platform: str, node_id: str) -> str:
        return f"{platform}|{node_id}"

    def is_done(self, platform: str, node_id: str) -> bool:
        stamp = self.data["progress"].get(self.progress_key(platform, node_id))
        return isinstance(stamp, (int, float)) and (time.time() - stamp) < RESUME_TTL_SECONDS

    def mark_done(self, platform: str, node_id: str) -> None:
        """标记节点完成并立即落盘——强退/断电时已学完的节点不丢。"""
        self.data["progress"][self.progress_key(platform, node_id)] = time.time()
        self.save()

    def prune_progress(self) -> int:
        now = time.time()
        expired = [
            k for k, v in self.data["progress"].items()
            if isinstance(v, (int, float)) and (now - v) >= RESUME_TTL_SECONDS
        ]
        for key in expired:
            del self.data["progress"][key]
        return len(expired)

    def clear_progress(self, platform: Optional[str] = None) -> int:
        if platform is None:
            count = len(self.data["progress"])
            self.data["progress"] = {}
        else:
            prefix = f"{platform}|"
            keys = [k for k in self.data["progress"] if k.startswith(prefix)]
            for key in keys:
                del self.data["progress"][key]
            count = len(keys)
        if count:
            self.save()
        return count

    # ------------------------------------------------------------------ #
    # 运行历史与结果
    # ------------------------------------------------------------------ #
    def start_run(self, platform: str) -> int:
        self.prune_progress()  # 顺手清理过期断点，避免文件无限增长
        run_id = max([int(r.get("id", 0)) for r in self.data["runs"] if isinstance(r, dict)] or [0]) + 1
        self.data["runs"].append({
            "id": run_id,
            "platform": platform,
            "started_at": time.time(),
            "finished_at": 0.0,
            "status_counts": {},
            "interrupted": False,
        })
        self.save()
        return run_id

    def finish_run(self, run_id: int, status_counts: Dict[str, int], interrupted: bool) -> None:
        for run in self.data["runs"]:
            if isinstance(run, dict) and int(run.get("id", 0)) == run_id:
                run["finished_at"] = time.time()
                run["status_counts"] = dict(status_counts)
                run["interrupted"] = interrupted
                break
        self.save()

    def add_result(self, run_id: int, platform: str, username: str, status: str,
                   message: str, stats: Dict[str, int]) -> None:
        self.data["results"].append({
            "run_id": run_id,
            "platform": platform,
            "username": username,
            "status": status,
            "message": message,
            "stats": dict(stats),
            "finished_at": time.time(),
        })

    def latest_run(self, platform: Optional[str] = None) -> Optional[RunRecord]:
        runs = [r for r in self.data["runs"] if isinstance(r, dict)]
        if platform:
            runs = [r for r in runs if r.get("platform") == platform]
        if not runs:
            return None
        raw = max(runs, key=lambda r: int(r.get("id", 0)))
        return RunRecord(
            id=int(raw.get("id", 0)),
            platform=str(raw.get("platform", "")),
            started_at=float(raw.get("started_at", 0.0)),
            finished_at=float(raw.get("finished_at", 0.0)),
            status_counts=dict(raw.get("status_counts") or {}),
            interrupted=bool(raw.get("interrupted", False)),
        )

    def status_counts(self, platform: Optional[str] = None) -> Dict[str, int]:
        """从最近一轮的结果统计状态计数。"""
        latest = self.latest_run(platform)
        if latest is None:
            return {}
        rows = [
            r for r in self.data["results"]
            if isinstance(r, dict) and int(r.get("run_id", 0)) == latest.id
            and (platform is None or r.get("platform") == platform)
        ]
        counts: Dict[str, int] = {}
        for row in rows:
            status = str(row.get("status", "unknown"))
            counts[status] = counts.get(status, 0) + 1
        return counts

    def results(self, platform: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        latest = self.latest_run(platform)
        if latest is None:
            return []
        rows = [
            r for r in self.data["results"]
            if isinstance(r, dict) and int(r.get("run_id", 0)) == latest.id
            and (platform is None or r.get("platform") == platform)
        ]
        return rows[-limit:]

    def clear_history(self) -> int:
        count = len(self.data["runs"]) + len(self.data["results"])
        self.data["runs"] = []
        self.data["results"] = []
        self.save()
        return count


__all__ = ["Store", "VERSION"]
