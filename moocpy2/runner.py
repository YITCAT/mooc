"""调度：一个账号一个线程，账号内课程/节点串行；每个账号一行原地刷新。"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from .accounts import Account
from .console import AccountLine, Console
from .client import (
    ApiError,
    Course,
    InvalidCredentialsError,
    NetworkError,
    StudyOptions,
    StudyStats,
    YingHua,
)
from .state import ResumeState


@dataclass
class AccountResult:
    username: str
    name: str
    status: str = "pending"  # pending/running/done/skipped/failed/bad-login
    message: str = ""
    stats: StudyStats = field(default_factory=StudyStats)
    line: str = ""


class Runner:
    def __init__(
        self,
        accounts: Sequence[Account],
        options: StudyOptions,
        state: ResumeState,
        console: Console,
        workers: int = 0,
        whitelist: Optional[Sequence[str]] = None,
        dry_run: bool = False,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self.accounts = list(accounts)
        self.options = options
        self.state = state
        self.console = console
        self.workers = workers
        self.whitelist = set(whitelist or ())
        self.dry_run = dry_run
        self.stop_event = stop_event or threading.Event()
        self.results: Dict[str, AccountResult] = {}
        self.invalid: List[Account] = []
        self.interrupted: bool = False

    def _save_invalid(self) -> str:
        """把密码错误账号落盘，便于后续单独处理。"""
        path = os.path.splitext(self.state.path)[0] + ".invalid.json"
        payload = {
            "updated": time.time(),
            "count": len(self.invalid),
            "accounts": [
                {"username": a.username, "name": a.name, "base_url": self._base_url(a)}
                for a in self.invalid
            ],
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        return path

    def _base_url(self, account: Account) -> str:
        return self.options.base_url

    def _prepare(self) -> List[Account]:
        """白名单优先；断点续传跳过已完成账号（白名单始终重查）。"""
        self.state.prune()
        ordered = sorted(
            self.accounts,
            key=lambda a: (0 if a.username in self.whitelist else 1,),
        )
        pending = []
        for account in ordered:
            key = f"{self._base_url(account)}|{account.username}"
            if account.username not in self.whitelist and self.state.is_done(
                account, self._base_url(account)
            ):
                result = AccountResult(account.username, account.name, "skipped", "已完成(断点)")
                self.results[key] = result
                continue
            pending.append(account)
        return pending

    @staticmethod
    def _status_label(status: str) -> str:
        return {
            "pending": "等待", "running": "刷课中", "done": "完成",
            "skipped": "跳过", "failed": "失败", "bad-login": "密码错",
            "interrupted": "已中断",
        }.get(status, status)

    def _line(self, result: AccountResult, detail: str) -> AccountLine:
        status = self._status_label(result.status)
        result.line = f"{result.username:<14} {result.name or result.username:<10} {status:<6} {detail}"
        return AccountLine(
            username=result.username,
            name=result.name,
            status=status,
            detail=detail,
        )

    def _render(self, key: str, result: AccountResult, note: str = "") -> None:
        self.console.update(key, self._line(result, note or result.message))

    def _finish(self, key: str, result: AccountResult) -> None:
        self.console.finish(key, self._line(result, result.message))

    def _run_account(self, account: Account) -> None:
        key = f"{self._base_url(account)}|{account.username}"
        result = self.results.get(key) or AccountResult(account.username, account.name)
        self.results[key] = result
        self.console.start(key, AccountLine(account.username, account.name, "等待"))

        if self.dry_run:
            result.status = "skipped"
            result.message = "dry-run"
            self._finish(key, result)
            return

        def log(message: str) -> None:
            self._render(key, result, message)

        opts = StudyOptions(
            base_url=self.options.base_url,
            school_id=self.options.school_id,
            heartbeat_interval=self.options.heartbeat_interval,
            heartbeat_step=self.options.heartbeat_step,
            max_restarts=self.options.max_restarts,
            stop_event=self.stop_event,
            solver=self.options.solver,
            log=log,
            timeout=self.options.timeout,
        )
        client = YingHua(account.username, account.password, opts)
        try:
            result.status = "running"
            self._render(key, result, "登录中")
            client.login()
            self._render(key, result, "拉取课程")
            courses = client.get_courses()
            total = sum(1 for c in courses if not c.closed and not c.finished)
            done_nodes = 0
            total_nodes = 0
            failed = 0
            for course in courses:
                if self.stop_event.is_set():
                    break
                if course.closed or course.finished:
                    continue
                self._render(key, result, f"{done_nodes}/{total_nodes or '?'} 节点")
                stats = client.study_course(course)
                total_nodes += stats.nodes
                done_nodes += stats.finished
                failed += stats.failed
            result.stats = StudyStats(total_nodes, done_nodes, 0, failed)
            if self.stop_event.is_set():
                result.status = "interrupted"
                result.message = "已中断（进度已保存，下次继续）"
            elif failed:
                result.status = "failed"
                result.message = f"{failed} 节点失败"
            else:
                result.status = "done"
                result.message = f"{done_nodes}/{total_nodes} 节点"
                self.state.mark_done(account, self._base_url(account))
        except InvalidCredentialsError as exc:
            result.status = "bad-login"
            result.message = str(exc)
            self.invalid.append(account)
        except (NetworkError, ApiError) as exc:
            result.status = "failed"
            result.message = str(exc)
        finally:
            client.close()
            self._finish(key, result)

    def request_stop(self) -> None:
        """请求中断：置位停止标志，正在运行的账号会在下一个检查点退出。"""
        self.stop_event.set()

    def run(self) -> Dict[str, AccountResult]:
        pending = self._prepare()

        workers = max(1, self.workers) if self.workers > 0 else max(1, min(20, len(pending)))
        try:
            if pending:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(self._run_account, a) for a in pending]
                    try:
                        for future in as_completed(futures):
                            future.result()
                    except KeyboardInterrupt:
                        # Ctrl+C：置停止标志让工作线程在检查点退出，再等它们收尾。
                        self.interrupted = True
                        self.stop_event.set()
                        self.console.notice("收到 Ctrl+C，正在安全停止并保存进度…（再按一次强制退出）")
                        for future in futures:
                            future.cancel()
                        for future in futures:
                            try:
                                future.result(timeout=30)
                            except Exception:  # pragma: no cover - 收尾阶段不抛错
                                pass
        finally:
            # 无论正常结束、中断还是异常，收尾都执行：标记未完成账号、落盘、汇总。
            for account in pending:
                key = f"{self._base_url(account)}|{account.username}"
                result = self.results.get(key)
                if result is None or result.status == "pending":
                    result = result or AccountResult(account.username, account.name)
                    result.status = "interrupted"
                    result.message = "未开始（已中断）"
                    self.results[key] = result
                    self.console.finish(key, self._line(result, result.message))

            self.state.save()
            self.invalid_path = self._save_invalid() if self.invalid else ""
            counts: Dict[str, int] = {}
            for result in self.results.values():
                counts[result.status] = counts.get(result.status, 0) + 1
            summary = "  ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            if self.interrupted:
                summary = "已中断  " + summary
            self.console.summary(f"总计 {len(self.results)} 账号: {summary}")
        return self.results


__all__ = ["Runner", "Console", "AccountResult"]
