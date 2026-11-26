"""应用编排：账号读取 + 断点状态 + 调度。

一个账号 = 一个线程；账号内课程与节点全部串行，账号之间并行。
"""

from __future__ import annotations

import csv
import json
import os
import signal
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .core import (
    ApiError,
    Course,
    InvalidCredentialsError,
    NetworkError,
    StudyOptions,
    StudyStats,
    YingHua,
)


@dataclass
class AccountLine:
    """终端一行所需的结构化数据（由 Runner 产生、Console 渲染）。"""

    username: str
    name: str
    status: str
    detail: str = ""


DEFAULT_ACCOUNTS_FILE = "账号密码.xlsx"
MAX_AUTO_WORKERS = 32  # 自动并行上限：单机并发账号数（密集显示，够用且风险可控）

_USERNAME_ALIASES = ("学号", "账号", "用户名", "username", "user", "编号")
_NAME_ALIASES = ("姓名", "名字", "name")
_PASSWORD_ALIASES = ("登录密码", "密码", "password", "pwd")


@dataclass(frozen=True)
class Account:
    username: str
    name: str
    password: str

    @property
    def display(self) -> str:
        return self.name or self.username


def _norm(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _find_column(header: Sequence[str], aliases: Sequence[str]) -> Optional[int]:
    for index, cell in enumerate(header):
        text = _norm(cell)
        if text in aliases:
            return index
    for index, cell in enumerate(header):
        text = _norm(cell)
        if any(alias in text for alias in aliases):
            return index
    return None


def _rows_from_csv(path: str) -> List[List[object]]:
    last_error: Optional[Exception] = None
    for encoding in ("utf-8-sig", "gbk", "utf-8"):
        try:
            with open(path, "r", encoding=encoding, newline="") as handle:
                return [list(row) for row in csv.reader(handle)]
        except (UnicodeError, OSError) as exc:
            last_error = exc
    raise ValueError(f"无法以 UTF-8/GBK 读取 CSV: {last_error}")


def _rows_from_xlsx(path: str) -> List[List[object]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确提示
        raise ValueError("读取 xlsx 需要 openpyxl，请先 pip install openpyxl") from exc
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        if sheet is None:
            raise ValueError("xlsx 没有可读取的工作表")
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()


def read_accounts(path: str = DEFAULT_ACCOUNTS_FILE) -> List[Account]:
    """从 xlsx（或 csv）读取账号，返回去重后的账号列表。"""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"找不到账号文件: {path}")

    rows = _rows_from_xlsx(path) if path.lower().endswith((".xlsx", ".xlsm")) else _rows_from_csv(path)
    if len(rows) < 2:
        raise ValueError(f"账号文件没有数据行: {path}")

    header = [_norm(cell) for cell in rows[0]]
    username_col = _find_column(header, _USERNAME_ALIASES)
    name_col = _find_column(header, _NAME_ALIASES)
    password_col = _find_column(header, _PASSWORD_ALIASES)

    if username_col is None:
        raise ValueError(f"账号文件缺少学号/用户名列，表头为: {header}")
    if password_col is None:
        raise ValueError(f"账号文件缺少登录密码列，表头为: {header}")

    accounts: List[Account] = []
    seen = set()
    for row in rows[1:]:
        def cell(index: Optional[int]) -> str:
            return _norm(row[index]) if index is not None and index < len(row) else ""

        username = cell(username_col)
        password = cell(password_col)
        if not username or not password:
            continue
        if username in seen:
            continue
        seen.add(username)
        accounts.append(Account(username=username, name=cell(name_col), password=password))

    if not accounts:
        raise ValueError(f"账号文件没有有效账号: {path}")
    return accounts


__all__ = ["Account", "read_accounts", "DEFAULT_ACCOUNTS_FILE"]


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


from .core import (
    ApiError,
    Course,
    InvalidCredentialsError,
    NetworkError,
    StudyOptions,
    StudyStats,
    YingHua,
)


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

    def _save_results(self) -> str:
        """把每个账号的明细写入 result.csv —— 屏幕不再逐个打印。"""
        path = os.path.splitext(self.state.path)[0] + ".result.csv"
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["学号", "姓名", "状态", "节点", "完成", "跳过", "失败", "说明"])
            for result in self.results.values():
                writer.writerow([
                    result.username, result.name, result.status,
                    result.stats.nodes, result.stats.finished,
                    result.stats.skipped, result.stats.failed, result.message,
                ])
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

    def _install_signal_handler(self) -> Optional[Any]:
        """主线程收到 SIGINT 时只置停止标志，不抛 KeyboardInterrupt。

        这样 Ctrl+C 能在任意阻塞点（登录、心跳等待、结果汇总）可靠生效，
        避免异常打断线程池导致收尾/落盘被跳过。返回旧 handler（用于恢复）。
        """
        if threading.current_thread() is not threading.main_thread():
            return None  # 工作线程里不能装信号处理器

        def handler(signum, frame):
            if self.stop_event.is_set():
                # 第二次 Ctrl+C：立即强制退出，不再等待
                self.console.notice("再次收到 Ctrl+C，强制退出")
                os._exit(130)
            self.interrupted = True
            self.stop_event.set()
            self.console.notice("收到 Ctrl+C，正在安全停止并保存进度…（再按一次强制退出）")

        try:
            return signal.signal(signal.SIGINT, handler)
        except (ValueError, OSError):  # pragma: no cover - 非主线程/平台不支持
            return None

    def run(self) -> Dict[str, AccountResult]:
        pending = self._prepare()
        # _prepare 已把断点续传跳过的账号放进 results；开局就把它们计入总进度，
        # 否则总进度条从 0 起算，跑完所有待办也到不了 100%。
        already_done = sum(1 for r in self.results.values() if r.status == "skipped")
        self.console.set_initial_done(already_done)

        workers = max(1, self.workers) if self.workers > 0 else max(1, min(MAX_AUTO_WORKERS, len(pending)))
        old_handler = self._install_signal_handler()
        try:
            if pending:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(self._run_account, a) for a in pending]
                    # 主线程循环 wait：Ctrl+C 经信号处理器置位 stop_event，
                    # 这里立刻取消未开始的账号并给在途请求有限宽限期，避免
                    # 一直等满 10s 心跳（登录阻塞尤其明显）。
                    try:
                        remaining = set(futures)
                        while remaining:
                            # 有界轮询：每 0.5s 检查一次停止标志，避免主线程
                            # 一直阻塞在 wait 上而错过 Ctrl+C 的停止请求。
                            done, remaining = wait(
                                remaining, timeout=0.5, return_when=FIRST_COMPLETED
                            )
                            for future in done:
                                try:
                                    future.result()
                                except Exception:
                                    pass
                            if self.stop_event.is_set():
                                for future in remaining:
                                    future.cancel()
                                if remaining:
                                    wait(remaining, timeout=5)
                                break
                    except KeyboardInterrupt:
                        # 兜底：极端情况下仍抛异常时也要置标志并触发安全收尾。
                        self.interrupted = True
                        self.stop_event.set()
                        for future in futures:
                            future.cancel()
        finally:
            if old_handler is not None:
                try:
                    signal.signal(signal.SIGINT, old_handler)
                except (ValueError, OSError):
                    pass
            for account in pending:
                key = f"{self._base_url(account)}|{account.username}"
                result = self.results.get(key)
                if result is None or result.status == "pending":
                    result = result or AccountResult(account.username, account.name)
                    result.status = "interrupted"
                    result.message = "未开始（已中断）"
                    self.results[key] = result

            self.state.save()
            self.invalid_path = self._save_invalid() if self.invalid else ""
            self.result_path = self._save_results()
            counts: Dict[str, int] = {}
            for result in self.results.values():
                counts[result.status] = counts.get(result.status, 0) + 1
            summary = "  ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            if self.interrupted:
                summary = "已中断  " + summary
            self.console.summary(f"总计 {len(self.results)} 账号: {summary}  明细: {self.result_path}")
        return self.results


__all__ = [
    "Account", "read_accounts", "DEFAULT_ACCOUNTS_FILE",
    "ResumeState", "DEFAULT_STATE_FILE", "TTL_SECONDS",
    "Runner", "AccountResult", "AccountLine",
]
