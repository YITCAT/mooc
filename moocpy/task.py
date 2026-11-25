"""任务调度。

原 Go 版 `pkg/task/task.go` 用 `chan Task` + 固定数量 goroutine 消费，
`limit` 为 0 时会零 worker 直接永久阻塞；worker 里 `logrus.Fatal` 会让
一个账号的密码错误杀掉整个进程。

这里用 `ThreadPoolExecutor` 实现并发，但做了两处改进：
* 各账号并发登录、并发拉课，一个慢学校不会拖住其它账号；
* 执行阶段 `limit` 是**总并发课程数**，任务按账号轮转提交，
  账号之间公平分享 worker，不会出现某个账号课程多就把名额占满的情况；
* worker 数至少为 1，且不会超过任务数；
* 单个任务失败只记录，不影响其它任务；
* 支持外部取消（Ctrl+C / 服务停止）。
"""

from __future__ import annotations

import threading
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Callable, Dict, List, Optional, Sequence

from .config import Config, User
from .errors import InvalidCredentialsError, LoginError, MoocError
from .logger import Logger, get_logger
from .models import Course
from .yinghua import StudyOptions, YingHua


@dataclass
class Task:
    """一门课 = 一个任务。"""

    user: User
    course: Course
    status: str = "pending"  # pending / running / done / skipped / failed
    message: str = ""
    stats: Dict[str, int] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"[{self.user.username}][{self.course.name}][courseId={self.course.id}]"


@dataclass
class TaskSummary:
    total: int = 0
    done: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: int = 0

    @property
    def ok(self) -> bool:
        return self.failed == 0

    def as_line(self) -> str:
        return (
            f"共 {self.total} 个任务: 完成 {self.done}, 跳过 {self.skipped}, "
            f"失败 {self.failed}" + (f", 取消 {self.cancelled}" if self.cancelled else "")
        )


class Runner:
    """把 `YingHua` 客户端与任务调度组合起来。"""

    def __init__(
        self,
        config: Config,
        options: Optional[StudyOptions] = None,
        solver: Optional[Callable[[bytes], str]] = None,
        logger: Optional[Logger] = None,
        account_parallel: int = 0,
        on_task_start: Optional[Callable[[Task], None]] = None,
        on_task_done: Optional[Callable[[Task], None]] = None,
    ) -> None:
        self.config = config
        self.options = options or StudyOptions()
        self.solver = solver
        self.log = logger or get_logger()
        self.tasks: List[Task] = []
        self.invalid_users: List[User] = []
        self._clients: Dict[str, YingHua] = {}
        self._lock = threading.Lock()
        self._active: Dict[str, int] = {}
        self._active_lock = threading.Lock()
        self.account_parallel = max(0, account_parallel)
        self._on_task_start = on_task_start
        self._on_task_done = on_task_done

    # ------------------------------------------------------------------ #
    # 客户端缓存：同一账号只登录一次
    # ------------------------------------------------------------------ #
    @staticmethod
    def _account_key(user: User) -> str:
        """区分账号：同一域名下手机号/学号可能重复，因此把 base_url 也算上。"""
        return f"{user.base_url}|{user.username}"

    def client_for(self, user: User) -> YingHua:
        key = self._account_key(user)
        with self._lock:
            client = self._clients.get(key)
            if client is None:
                client = YingHua(
                    user,
                    options=self.options,
                    solver=self.solver,
                    logger=self.log,
                )
                self._clients[key] = client
            return client

    # ------------------------------------------------------------------ #
    # 空闲连接回收：同一账号没有正在执行的任务时释放连接池
    # ------------------------------------------------------------------ #
    def _enter_account(self, user: User) -> str:
        key = self._account_key(user)
        with self._active_lock:
            self._active[key] = self._active.get(key, 0) + 1
        return key

    def _leave_account(self, key: str) -> None:
        with self._active_lock:
            remaining = self._active.get(key, 0) - 1
            if remaining > 0:
                self._active[key] = remaining
                return
            self._active.pop(key, None)
            # 在锁内关闭，避免同一账号的下一个任务刚好开始建连时把连接池关掉
            with self._lock:
                client = self._clients.get(key)
            if client is not None:
                client.close_idle()

    # ------------------------------------------------------------------ #
    # 任务收集
    # ------------------------------------------------------------------ #
    def collect(
        self, on_account_done: Optional[Callable[[User], None]] = None
    ) -> List[Task]:
        """并发登录每个账号并展开课程列表，单个账号失败不影响其它账号。"""
        users = list(self.config.users)
        if not users:
            self.tasks = []
            return []

        # 先按配置顺序创建客户端（同一账号复用同一个会话），
        # 再并发登录，避免一个慢学校拖住其它账号。
        clients: Dict[str, YingHua] = {}
        for user in users:
            if self._cancelled():
                break
            clients[self._account_key(user)] = self.client_for(user)

        def fetch(user: User) -> List[Task]:
            # 取消后不再为排队中的账号发起登录，避免 Ctrl+C 后还要等全部账号登录完
            if self._cancelled():
                return []
            client = clients.get(self._account_key(user))
            if client is None:
                return []
            try:
                data = client.login()
                courses = client.get_courses()
            except InvalidCredentialsError as exc:
                # 只有服务端明确判定账号/密码错误才进入剔除名单
                self.log.error("[%s] 账号或密码错误: %s", user.username, exc)
                with self._lock:
                    self.invalid_users.append(user)
                return []
            except LoginError as exc:
                # 系统繁忙、账号锁定、验证码异常等临时失败：只跳过，不能误删账号
                self.log.error("[%s] 登录失败（未剔除）: %s", user.username, exc)
                return []
            except MoocError as exc:
                self.log.error("[%s] 登录/获取课程失败: %s", user.username, exc)
                return []
            except Exception as exc:  # 防御：任何异常都不该终止整个流程
                self.log.exception("[%s] 登录/获取课程异常: %s", user.username, exc)
                return []
            finally:
                client.close_idle()

            if data.name:
                self.log.info(
                    "[%s] 登录成功，用户: %s(%s)，课程数: %s",
                    user.username,
                    data.name,
                    data.number,
                    len(courses),
                )
            else:
                self.log.info("[%s] 登录成功，课程数: %s", user.username, len(courses))

            return [Task(user=user, course=course) for course in courses]

        if not clients:
            self.tasks = []
            return []

        tasks: List[Task] = []
        # 账号级并行时允许 N 个账号同时登录；未设置 threads 时仍用 limit 控制，避免登录风暴
        login_workers = max(1, self.config.limit)
        if self.account_parallel > 0:
            login_workers = max(login_workers, self.account_parallel)
        with ThreadPoolExecutor(
            max_workers=min(len(clients), login_workers),
            thread_name_prefix="mooc-login",
        ) as pool:
            # map 按 users 顺序返回，保证任务顺序与配置一致
            for user, user_tasks in zip(users, pool.map(fetch, users)):
                if self._cancelled():
                    break
                tasks.extend(user_tasks)
                if on_account_done is not None:
                    try:
                        on_account_done(user)
                    except Exception:  # pragma: no cover - 进度条不应影响业务
                        pass

        self.tasks = tasks
        return tasks

    # ------------------------------------------------------------------ #
    # 执行
    # ------------------------------------------------------------------ #
    def run_task(self, task: Task) -> Task:
        try:
            return self._run_task(task)
        finally:
            callback = self._on_task_done
            if callback is not None:
                try:
                    callback(task)
                except Exception:  # pragma: no cover - 进度条不应影响业务
                    pass

    def _run_task(self, task: Task) -> Task:
        course = task.course
        if course.closed:
            task.status = "skipped"
            task.message = "课程已结课"
            self.log.info("%s 已结课，跳过", task.label)
            return task

        if course.finished:
            task.status = "skipped"
            task.message = "课程已完成"
            self.log.info("%s 进度已达 100%%，跳过", task.label)
            return task

        if self._cancelled():
            task.status = "skipped"
            task.message = "已取消"
            return task

        callback = self._on_task_start
        if callback is not None:
            try:
                callback(task)
            except Exception:  # pragma: no cover - 面板不应影响业务
                pass

        task.status = "running"
        self.log.info("%s 开始学习，当前进度 %.0f%%", task.label, course.progress * 100)

        try:
            client = self.client_for(task.user)
            key = self._enter_account(task.user)
            try:
                stats = client.study_course(course)
            finally:
                self._leave_account(key)
        except MoocError as exc:
            task.status = "failed"
            task.message = str(exc)
            self.log.error("%s 学习失败: %s", task.label, exc)
            return task
        except Exception as exc:
            task.status = "failed"
            task.message = str(exc)
            self.log.exception("%s 学习异常: %s", task.label, exc)
            return task

        task.stats = stats
        unfinished = stats.get("skipped", 0)
        if stats.get("failed"):
            task.status = "failed"
            task.message = f"{stats['failed']} 个节点失败"
            self.log.warning("%s 部分节点失败: %s", task.label, stats)
        elif unfinished or (self._cancelled() and not stats.get("finished")):
            # 取消或达到心跳上限时节点没有学完，不能标记为「已完成」
            task.status = "skipped"
            if self._cancelled():
                task.message = "已取消"
                self.log.warning("%s 已取消，仍有节点未完成: %s", task.label, stats)
            else:
                task.message = f"{unfinished} 个节点未完成"
                self.log.warning("%s 有节点未完成: %s", task.label, stats)
        else:
            task.status = "done"
            task.message = "已完成"
            self.log.info(
                "%s 学习结束: 节点 %s 个，完成 %s 个，跳过 %s 个",
                task.label,
                stats.get("nodes", 0),
                stats.get("finished", 0),
                stats.get("skipped", 0),
            )
        return task

    def _fair_order(self, tasks: Sequence[Task]) -> List[Task]:
        """按账号轮转排序，避免某个账号课程多就把 worker 全占满。"""
        groups = self._group_tasks(tasks)
        ordered: List[Task] = []
        for batch in zip_longest(*groups.values()):
            ordered.extend(task for task in batch if task is not None)
        return ordered

    def _group_tasks(self, tasks: Sequence[Task]) -> Dict[str, List[Task]]:
        groups: Dict[str, List[Task]] = {}
        for task in tasks:
            groups.setdefault(self._account_key(task.user), []).append(task)
        return groups

    @staticmethod
    def _tally(summary: TaskSummary, pending: Sequence[Task]) -> None:
        for task in pending:
            if task.status == "done":
                summary.done += 1
            elif task.status == "failed":
                summary.failed += 1
            elif task.status == "skipped":
                if task.message == "已取消":
                    summary.cancelled += 1
                else:
                    summary.skipped += 1

    def _run_shared(self, ordered: Sequence[Task]) -> None:
        """未指定账号并发上限时：所有账号共享 limit 个课程 worker。"""
        workers = self.config.effective_limit(len(ordered))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mooc") as pool:
            futures: Dict[Future, Task] = {
                pool.submit(self.run_task, task): task for task in ordered
            }
            try:
                for future in as_completed(futures):
                    task = futures[future]
                    try:
                        future.result()
                    except Exception as exc:  # pragma: no cover - run_task 已兜底
                        task.status = "failed"
                        task.message = str(exc)
            except KeyboardInterrupt:
                self.cancel()
                for future in futures:
                    future.cancel()
                raise

    def _run_account_group(self, group: Sequence[Task]) -> None:
        """一个账号内部并发刷多门课，最多 limit 门。"""
        workers = self.config.effective_limit(len(group))
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="mooc-course"
        ) as pool:
            futures: Dict[Future, Task] = {
                pool.submit(self.run_task, task): task for task in group
            }
            for future in as_completed(futures):
                task = futures[future]
                try:
                    future.result()
                except Exception as exc:  # pragma: no cover - run_task 已兜底
                    task.status = "failed"
                    task.message = str(exc)

    def _run_account_groups(self, groups: Sequence[Sequence[Task]]) -> None:
        """账号之间并行：每个账号一个调度线程，账号内再按 limit 并刷课程。"""
        with ThreadPoolExecutor(
            max_workers=max(1, len(groups)), thread_name_prefix="mooc-account"
        ) as pool:
            futures = [pool.submit(self._run_account_group, group) for group in groups]
            try:
                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception as exc:  # pragma: no cover
                        self.log.exception("账号调度异常: %s", exc)
            except KeyboardInterrupt:
                self.cancel()
                for future in futures:
                    future.cancel()
                raise

    def run(self, tasks: Optional[Sequence[Task]] = None) -> TaskSummary:
        pending = list(tasks if tasks is not None else self.tasks)
        summary = TaskSummary(total=len(pending))
        if not pending:
            self.log.warning("没有可执行的任务")
            return summary

        groups = list(self._group_tasks(pending).values())
        ordered = self._fair_order(pending)
        if self.account_parallel > 0:
            self.log.info(
                "开始执行 %s 个任务，%s 个账号并行，每账号最多 %s 门课（总并发上限 %s）",
                len(pending),
                len(groups),
                self.config.limit,
                len(groups) * max(1, self.config.limit),
            )
        else:
            workers = self.config.effective_limit(len(pending))
            self.log.info(
                "开始执行 %s 个任务，%s 个账号轮流调度，总并发数 %s",
                len(pending),
                len(groups),
                workers,
            )

        cancelled = False
        try:
            if self.account_parallel > 0:
                self._run_account_groups(groups)
            else:
                self._run_shared(ordered)
        except KeyboardInterrupt:
            cancelled = True
            self.log.warning("收到中断信号，正在停止...")
            raise
        finally:
            self._tally(summary, pending)
            if cancelled:
                summary.cancelled += sum(
                    1 for task in pending if task.status in {"pending", "running"}
                )

        self.log.info(summary.as_line())
        if summary.ok and not cancelled:
            self.log.info("恭喜您, 所有任务都已全部完成~~~")
        return summary

    # ------------------------------------------------------------------ #
    # 取消
    # ------------------------------------------------------------------ #
    def cancel(self) -> None:
        stop = self.options.stop_event
        if stop is not None:
            stop.set()

    def _cancelled(self) -> bool:
        stop = self.options.stop_event
        return stop is not None and stop.is_set()


__all__ = ["Task", "TaskSummary", "Runner"]
