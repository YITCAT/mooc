"""英华学堂客户端（精简版）。

相对旧版 yinghua.py 的关键简化：
* 去掉独立的进度轮询线程 + Lock + Event，进度查询直接并入心跳循环；
* 账号内全程串行（课程一个接一个、节点一个接一个），不再有课程线程池；
* 日志只调一次回调，不做 rich 着色 / [TID] 前缀 / 正则二次解析。
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# --------------------------------------------------------------------------- #
# 常量（与原版一致）
# --------------------------------------------------------------------------- #
LOGIN_PLATFORM = "Android"
LOGIN_PUSH_ID = "140fe1da9e67b9c14a7"
LOGIN_IMG_SIGN = "533560501d19cc30271a850810b09e3e"
LOGIN_IMG_CODE = "cryd"

LOGIN_PATH = "/api/login.json"
COURSE_PATH = "/api/course.json"
CHAPTER_PATH = "/api/course/chapter.json"
NODE_STUDY_PATH = "/api/node/study.json"
NODE_VIDEO_PATH = "/api/node/video.json"
CAPTCHA_PATH = "/service/code/aa"

CAPTCHA_SOLVER_URL = "https://api.opop.vip/captcha/recognize"
MAX_CAPTCHA_RETRIES = 3
MAX_NETWORK_ERRORS = 10

USER_AGENTS = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.1 Mobile/15E148 Safari/604.1",
)
DEFAULT_TIMEOUT = 15.0


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #
class MoocError(Exception):
    pass


class NetworkError(MoocError):
    pass


class ApiError(MoocError):
    def __init__(self, message: str, code: int = 0, need_code: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.need_code = need_code


class InvalidCredentialsError(ApiError):
    pass


class StudyError(MoocError):
    pass


_CREDENTIAL_HINTS = (
    "密码错误", "密码不正确", "密码有误", "密码不对", "账号或密码", "帐号或密码",
    "用户名或密码", "账号不存在", "帐号不存在", "用户不存在", "用户名不存在",
    "学号不存在", "学生信息不存在", "invalid password", "incorrect password",
    "wrong password", "user not found", "account not found",
)


def _credential_error(message: str) -> bool:
    text = (message or "").lower()
    return any(hint in text for hint in _CREDENTIAL_HINTS)


# --------------------------------------------------------------------------- #
# 数据助手
# --------------------------------------------------------------------------- #
def as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def as_str(value: Any, default: str = "") -> str:
    return default if value is None else value if isinstance(value, str) else str(value)


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _result(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return _dict(payload.get("result"))


def _data(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return _dict(_result(payload).get("data"))


def _list(value: Any) -> List[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


@dataclass(frozen=True)
class Course:
    id: int
    name: str
    progress: float
    state: int

    @property
    def finished(self) -> bool:
        return self.progress >= 1.0

    @property
    def closed(self) -> bool:
        return self.state == 2

    @classmethod
    def parse(cls, payload: Mapping[str, Any]) -> "Course":
        return cls(
            id=as_int(payload.get("id")),
            name=as_str(payload.get("name")),
            progress=as_float(payload.get("progress")),
            state=as_int(payload.get("state")),
        )


@dataclass(frozen=True)
class Node:
    id: int
    name: str
    idx: int

    @classmethod
    def parse(cls, payload: Mapping[str, Any]) -> "Node":
        return cls(
            id=as_int(payload.get("id")),
            name=as_str(payload.get("name")),
            idx=as_int(payload.get("idx")),
        )


@dataclass
class ProgressInfo:
    finished: bool = False
    percent: float = 0.0
    duration: int = 0


@dataclass
class StudyStats:
    nodes: int = 0
    finished: int = 0
    skipped: int = 0
    failed: int = 0


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #
def build_session(timeout: float = DEFAULT_TIMEOUT) -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    retry = Retry(
        total=3, connect=3, read=3, backoff_factor=0.4,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    original = session.request

    def request(method: str, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", timeout)
        return original(method, url, **kwargs)

    session.request = request  # type: ignore[method-assign]
    return session


@dataclass
class StudyOptions:
    base_url: str = "https://yit.xinghanjjkj.com"
    school_id: int = 0
    heartbeat_interval: float = 3.0
    heartbeat_step: int = 3
    max_restarts: int = 3
    poll_every: int = 3      # 每 N 次心跳才查一次服务端进度（估算填补间隙）
    jitter: float = 0.3      # 心跳间隔抖动比例，避免整齐的请求节律
    stop_event: Optional[Any] = None
    solver: Optional[Callable[[bytes], str]] = None
    log: Optional[Callable[[str], None]] = None
    timeout: float = DEFAULT_TIMEOUT


def default_solver(image: bytes) -> str:
    """把验证码图片交给第三方打码平台。"""
    session = build_session(timeout=20.0)
    try:
        response = session.post(
            CAPTCHA_SOLVER_URL,
            files={"file": ("image.png", image, "image/png")},
            timeout=20.0,
        )
        if response.status_code != 200:
            raise StudyError(f"打码平台 HTTP {response.status_code}")
        payload = response.json()
        if payload.get("status") != "ok":
            raise StudyError(f"打码平台失败: {payload.get('message')!r}")
        text = payload.get("data")
        if not isinstance(text, str) or not text.strip():
            raise StudyError(f"打码平台无有效结果: {text!r}")
        return text.strip()
    except requests.RequestException as exc:
        raise StudyError(f"打码平台请求失败: {exc}") from exc
    finally:
        session.close()


class YingHua:
    """一个账号一个实例，账号内所有操作串行。"""

    def __init__(self, username: str, password: str, options: StudyOptions) -> None:
        self.username = username
        self.password = password
        self.options = options
        self.base_url = options.base_url.rstrip("/")
        self.session = build_session(options.timeout)
        self.token = ""
        self._logged_in = False
        self._solver = options.solver or default_solver
        self._progress = ProgressInfo()

    # ------------------------------------------------------------------ #
    def _emit(self, message: str) -> None:
        if self.options.log:
            self.options.log(message)

    def _post(self, path: str, data: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        form: Dict[str, str] = {}
        if data:
            form = {key: "" if value is None else str(value) for key, value in data.items()}
        if self.token:
            form["token"] = self.token
        try:
            response = self.session.post(
                f"{self.base_url}{path}", data=form, timeout=self.options.timeout
            )
        except requests.RequestException as exc:
            raise NetworkError(f"{path} 请求失败: {exc}") from exc
        if response.status_code != 200:
            raise NetworkError(f"{path} HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise NetworkError(f"{path} 非 JSON: {response.text[:120]!r}") from exc
        if not isinstance(payload, dict):
            raise NetworkError(f"{path} 返回结构异常")
        return payload

    # ------------------------------------------------------------------ #
    def login(self) -> None:
        payload = self._post(LOGIN_PATH, {
            "platform": LOGIN_PLATFORM,
            "username": self.username,
            "password": self.password,
            "pushId": LOGIN_PUSH_ID,
            "school_id": self.options.school_id,
            "imgSign": LOGIN_IMG_SIGN,
            "imgCode": LOGIN_IMG_CODE,
        })
        code = as_int(payload.get("_code"))
        if code != 0 or payload.get("status") is False:
            message = as_str(payload.get("msg"), "登录失败")
            if _credential_error(message):
                raise InvalidCredentialsError(message, code=code)
            raise ApiError(message, code=code)
        self.token = as_str(_data(payload).get("token"))
        self._logged_in = True

    def ensure_login(self) -> None:
        if not self._logged_in:
            self.login()

    # ------------------------------------------------------------------ #
    def get_courses(self) -> List[Course]:
        self.ensure_login()
        payload = self._post(COURSE_PATH)
        code = as_int(payload.get("_code"))
        if code != 0:
            raise ApiError(as_str(payload.get("msg"), "课程列表失败"), code=code)
        return [Course.parse(item) for item in _list(_result(payload).get("list"))]

    def get_nodes(self, course_id: int) -> List[Node]:
        self.ensure_login()
        payload = self._post(CHAPTER_PATH, {"courseId": course_id})
        code = as_int(payload.get("_code"))
        if code != 0:
            raise ApiError(as_str(payload.get("msg"), "章节列表失败"), code=code)
        nodes: List[Node] = []
        for chapter in _list(_result(payload).get("list")):
            for raw in _list(_dict(chapter).get("nodeList")):
                node = Node.parse(raw)
                # tabVideo / videoState 字段在精简模型里不保留，按原始 payload 判断
                if as_bool(_dict(raw).get("tabVideo")):
                    nodes.append(node)
        return nodes

    def get_progress(self, node_id: int) -> ProgressInfo:
        payload = self._post(NODE_VIDEO_PATH, {"nodeId": node_id})
        code = as_int(payload.get("_code"))
        if code != 0:
            raise ApiError(as_str(payload.get("msg"), "进度查询失败"), code=code)
        data = _data(payload)
        total = _dict(data.get("study_total"))
        return ProgressInfo(
            finished=as_str(total.get("state")) == "2",
            percent=as_float(total.get("progress")) * 100.0,
            duration=as_int(data.get("videoDuration")),
        )

    def _resume_point(self, node: Node) -> tuple[bool, int]:
        try:
            info = self.get_progress(node.id)
        except (ApiError, NetworkError):
            return False, 1
        if info.finished:
            return True, 0
        ratio = min(1.0, max(0.0, info.percent / 100.0))
        studied = int(info.duration * ratio)
        if studied > 0:
            return False, max(1, studied + self.options.heartbeat_step)
        return False, 1

    # ------------------------------------------------------------------ #
    def _captcha(self) -> str:
        image = self.session.get(
            f"{self.base_url}{CAPTCHA_PATH}?t={time.time_ns()}",
            timeout=self.options.timeout,
        ).content
        if not image:
            raise StudyError("验证码为空")
        try:
            return self._solver(image).strip()
        except Exception as exc:
            raise StudyError(f"验证码失败: {exc}") from exc

    def _heartbeat(self, node: Node, study_time: int, study_id: int) -> Optional[int]:
        form: Dict[str, Any] = {
            "nodeId": node.id,
            "studyTime": study_time,
            "studyId": study_id,
        }
        for attempt in range(MAX_CAPTCHA_RETRIES):
            payload = self._post(NODE_STUDY_PATH, form)
            code = as_int(payload.get("_code"))
            if code == 0:
                return as_int(_data(payload).get("studyId")) or study_id
            if not as_bool(payload.get("need_code")):
                raise StudyError(as_str(payload.get("msg"), "心跳失败"))
            if attempt == MAX_CAPTCHA_RETRIES - 1:
                raise StudyError("验证码重发失败")
            form["code"] = f"{self._captcha()}_"
        return None

    def study_node(self, node: Node, start_time: int = 1) -> bool:
        """把单节点刷到完成。返回 True=完成，False=被取消/放弃。"""
        for restart in range(self.options.max_restarts + 1):
            study_time = max(1, start_time)
            study_id = 0
            errors = 0
            first = True
            heartbeats = 0
            poll_every = max(1, self.options.poll_every)
            while first or not self._progress.finished:
                first = False
                if self._stopped():
                    return False
                try:
                    new_id = self._heartbeat(node, study_time, study_id)
                    if new_id is not None:
                        study_id = new_id
                    errors = 0
                    heartbeats += 1
                    # 进度降频：每 N 次心跳才真查一次服务端，其余用 studyTime/duration
                    # 估算百分比填补间隙——服务端请求量降到 1/N，进度条依旧平滑。
                    # 首次、无时长信息、或 studyTime 追平日强制作真查以校准/确认完成。
                    duration = self._progress.duration
                    due = (
                        heartbeats == 1                 # 节点开头真查一次，拿到准确时长
                        or heartbeats % poll_every == 0
                        or duration <= 0
                        or study_time >= duration       # 追平服务端时长时必查，确认完成
                    )
                    if due:
                        self._progress = self.get_progress(node.id)
                    else:
                        pct = min(99.0, study_time / duration * 100.0)
                        self._progress = ProgressInfo(False, pct, duration)
                    self._emit(
                        f"  [{node.name}] {self._progress.percent:.0f}% "
                        f"(studyId={study_id})"
                    )
                except NetworkError as exc:
                    errors += 1
                    self._emit(f"  [{node.name}] 网络错误: {exc}")
                    if errors >= MAX_NETWORK_ERRORS:
                        break
                    self._sleep()
                    continue
                except StudyError as exc:
                    self._emit(f"  [{node.name}] {exc}")
                    break
                if self._progress.finished:
                    return True
                study_time += self.options.heartbeat_step
                self._sleep()
            if self._stopped():
                return False
            if self._progress.finished:
                return True
            self._emit(
                f"  [{node.name}] 第 {restart + 1} 次未完成，"
                f"重试 {self.options.max_restarts - restart} 次"
            )
            start_time = 1
        return False

    def study_course(self, course: Course) -> StudyStats:
        stats = StudyStats()
        self.ensure_login()
        for node in self.get_nodes(course.id):
            if self._stopped():
                break
            stats.nodes += 1
            try:
                already, start = self._resume_point(node)
                if already:
                    stats.finished += 1
                    self._emit(f"  [{node.name}] 已学完")
                    continue
                if self.study_node(node, start):
                    stats.finished += 1
                else:
                    stats.skipped += 1
            except (ApiError, NetworkError, StudyError) as exc:
                stats.failed += 1
                self._emit(f"  [{node.name}] 失败: {exc}")
        return stats

    # ------------------------------------------------------------------ #
    def _stopped(self) -> bool:
        stop = self.options.stop_event
        return stop is not None and stop.is_set()

    def _sleep(self) -> None:
        # 抖动：间隔在 ±jitter 范围内随机浮动，平均仍等于 heartbeat_interval，
        # 保持 studyTime 与真实时间 1:1，同时避免所有账号整齐节律被风控识别。
        jitter = max(0.0, min(1.0, self.options.jitter))
        delay = self.options.heartbeat_interval * (1.0 + random.uniform(-jitter, jitter))
        delay = max(0.1, delay)
        stop = self.options.stop_event
        if stop is not None:
            stop.wait(delay)
        else:
            time.sleep(delay)

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:  # pragma: no cover
            pass


__all__ = [
    "YingHua", "StudyOptions", "StudyStats", "Course", "Node", "ProgressInfo",
    "MoocError", "NetworkError", "ApiError", "InvalidCredentialsError", "StudyError",
]
