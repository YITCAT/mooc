"""英华学堂平台适配器（第一个平台）。

刷课逻辑完整移植自原 core.py，保持服务端真值、心跳、验证码策略不变；
只是把"账号/课程/节点/进度"统一成跨平台模型，并把错误换成统一异常。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Mapping, Optional

import requests

from .. import platforms
from ..config import (
    LOGIN_BACKOFF, LOGIN_RETRIES, LOGIN_TIMEOUT,
    DEFAULT_BASE_URL, DEFAULT_SCHOOL_ID, DEFAULT_INTERVAL, DEFAULT_STEP,
    DEFAULT_MAX_RESTARTS, DEFAULT_TIMEOUT, get_logger,
)
from ..errors import (
    ApiError, InvalidCredentialsError, NetworkError, StudyError,
)
from ..http import build_session
from ..models import Account, Course, Node, Progress

# --------------------------------------------------------------------------- #
# 英华学堂接口常量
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

log = get_logger("yinghua")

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
def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_str(value: Any, default: str = "") -> str:
    return default if value is None else value if isinstance(value, str) else str(value)


def _as_bool(value: Any) -> bool:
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


def _list(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _redact(text: str) -> str:
    """避免服务端异常回显里带出密码/token。"""
    import re
    return re.sub(
        r"(?i)((?:password|passwd|pwd|token)\s*[=:]\s*)[^\s&,]+",
        r"\1***", text or "",
    )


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


# --------------------------------------------------------------------------- #
# 适配器
# --------------------------------------------------------------------------- #
class YingHuaAdapter:
    name = "yinghua"
    display_name = "英华学堂"

    def __init__(self, account: Account, options: Optional[dict] = None) -> None:
        self.account = account
        opts = dict(options or {})
        self.base_url = str(opts.get("base_url", DEFAULT_BASE_URL)).rstrip("/")
        self.school_id = _as_int(opts.get("school_id", DEFAULT_SCHOOL_ID))
        self.interval = float(opts.get("interval", DEFAULT_INTERVAL))
        self.step = _as_int(opts.get("step", DEFAULT_STEP))
        self.max_restarts = _as_int(opts.get("max_restarts", DEFAULT_MAX_RESTARTS))
        self.timeout = float(opts.get("timeout", DEFAULT_TIMEOUT))
        self.stop_event = opts.get("stop_event")

        self.session = build_session(self.timeout)
        # 登录用独立的短超时/少重试会话，失败要快；刷课会话保持稳健参数。
        self._login_session = build_session(
            LOGIN_TIMEOUT, retries=LOGIN_RETRIES, backoff=LOGIN_BACKOFF
        )
        self.token = ""
        self._logged_in = False
        self._solver = opts.get("solver") or default_solver

    # ------------------------------------------------------------------ #
    def _post(self, path: str, data: Optional[Mapping[str, Any]] = None,
              *, session: Optional[requests.Session] = None) -> Dict[str, Any]:
        form: Dict[str, str] = {}
        if data:
            form = {key: "" if value is None else str(value) for key, value in data.items()}
        if self.token:
            form["token"] = self.token
        sess = session or self.session
        try:
            response = sess.post(f"{self.base_url}{path}", data=form)
        except requests.RequestException as exc:
            raise NetworkError(f"{path} 请求失败: {exc}") from exc
        if response.status_code != 200:
            raise NetworkError(f"{path} HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise NetworkError(f"{path} 非 JSON: {_redact(response.text[:120])!r}") from exc
        if not isinstance(payload, dict):
            raise NetworkError(f"{path} 返回结构异常")
        return payload

    def login(self) -> None:
        payload = self._post(LOGIN_PATH, {
            "platform": LOGIN_PLATFORM,
            "username": self.account.username,
            "password": self.account.password,
            "pushId": LOGIN_PUSH_ID,
            "school_id": self.school_id,
            "imgSign": LOGIN_IMG_SIGN,
            "imgCode": LOGIN_IMG_CODE,
        }, session=self._login_session)
        code = _as_int(payload.get("_code"))
        if code != 0 or payload.get("status") is False:
            message = _as_str(payload.get("msg"), "登录失败")
            if _credential_error(message):
                raise InvalidCredentialsError(message)
            raise ApiError(message)
        self.token = _as_str(_data(payload).get("token"))
        self._logged_in = True

    def _ensure_login(self) -> None:
        if not self._logged_in:
            self.login()

    def get_courses(self) -> list[Course]:
        self._ensure_login()
        payload = self._post(COURSE_PATH)
        code = _as_int(payload.get("_code"))
        if code != 0:
            raise ApiError(_as_str(payload.get("msg"), "课程列表失败"))
        return [
            Course(
                id=_as_str(_dict(item).get("id")),
                name=_as_str(_dict(item).get("name")),
                progress=_as_float(_dict(item).get("progress")),
                state=_as_int(_dict(item).get("state")),
            )
            for item in _list(_result(payload).get("list"))
        ]

    def get_nodes(self, course: Course) -> list[Node]:
        self._ensure_login()
        payload = self._post(CHAPTER_PATH, {"courseId": course.id})
        code = _as_int(payload.get("_code"))
        if code != 0:
            raise ApiError(_as_str(payload.get("msg"), "章节列表失败"))
        nodes: list[Node] = []
        for chapter in _list(_result(payload).get("list")):
            for raw in _list(_dict(chapter).get("nodeList")):
                if _as_bool(_dict(raw).get("tabVideo")):
                    nodes.append(Node(
                        id=_as_str(_dict(raw).get("id")),
                        name=_as_str(_dict(raw).get("name")),
                        index=_as_int(_dict(raw).get("idx")),
                    ))
        return nodes

    def get_progress(self, node: Node) -> Progress:
        payload = self._post(NODE_VIDEO_PATH, {"nodeId": node.id})
        code = _as_int(payload.get("_code"))
        if code != 0:
            raise ApiError(_as_str(payload.get("msg"), "进度查询失败"))
        data = _data(payload)
        total = _dict(data.get("study_total"))
        # 服务端 progress 约定为 0~1 的比率；兼容个别接口返回 0~100 的百分比。
        ratio = _as_float(total.get("progress"))
        if ratio > 1.0:
            ratio /= 100.0
        return Progress(
            finished=_as_str(total.get("state")) == "2",
            percent=min(100.0, max(0.0, ratio * 100.0)),
            duration=_as_int(data.get("videoDuration")),
        )

    def resume_point(self, node: Node) -> tuple[bool, int]:
        try:
            info = self.get_progress(node)  # 传 Node 对象，不是字符串 id
        except (ApiError, NetworkError) as exc:
            log.warning("[%s] 进度查询失败，将从头开始: %s", node.name, exc)
            return False, 1
        if info.finished:
            return True, 0
        ratio = min(1.0, max(0.0, info.percent / 100.0))
        studied = int(info.duration * ratio)
        if studied > 0:
            return False, max(1, studied + self.step)
        return False, 1

    def _captcha(self) -> str:
        image = self.session.get(
            f"{self.base_url}{CAPTCHA_PATH}?t={time.time_ns()}"
        ).content
        if not image:
            raise StudyError("验证码为空")
        try:
            return self._solver(image).strip()
        except Exception as exc:
            raise StudyError(f"验证码失败: {exc}") from exc

    def _heartbeat(self, node: Node, study_time: int, study_id: int) -> Optional[int]:
        form: Dict[str, Any] = {
            "nodeId": node.id, "studyTime": study_time, "studyId": study_id,
        }
        for attempt in range(MAX_CAPTCHA_RETRIES):
            payload = self._post(NODE_STUDY_PATH, form)
            code = _as_int(payload.get("_code"))
            if code == 0:
                return _as_int(_data(payload).get("studyId")) or study_id
            if not _as_bool(payload.get("need_code")):
                raise StudyError(_as_str(payload.get("msg"), "心跳失败"))
            if attempt == MAX_CAPTCHA_RETRIES - 1:
                raise StudyError("验证码重发失败")
            form["code"] = f"{self._captcha()}_"
        return None

    def _stopped(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def _sleep(self) -> None:
        if self.stop_event is not None:
            self.stop_event.wait(self.interval)
        else:
            time.sleep(self.interval)

    def study_node(self, node: Node, start_time: int = 1,
                   log: Optional[Callable[[str], None]] = None) -> bool:
        """把单节点刷到完成。返回 True=完成，False=被取消/放弃。"""
        progress = Progress()
        for restart in range(self.max_restarts + 1):
            study_time = max(1, start_time)
            study_id = 0
            errors = 0
            first = True
            while first or not progress.finished:
                first = False
                if self._stopped():
                    return False
                try:
                    new_id = self._heartbeat(node, study_time, study_id)
                    if new_id is not None:
                        study_id = new_id
                    errors = 0
                    # 服务端真值：显示的就是当前进度，换节点归零是正常现象。
                    progress = self.get_progress(node)
                    if log:
                        log(f"节点 {progress.percent:.0f}% [{node.name}]")
                except NetworkError as exc:
                    errors += 1
                    if log:
                        log(f"[{node.name}] 网络错误: {exc}")
                    if errors >= MAX_NETWORK_ERRORS:
                        break
                    self._sleep()
                    continue
                except StudyError as exc:
                    if log:
                        log(f"[{node.name}] {exc}")
                    break
                if progress.finished:
                    return True
                study_time += self.step
                self._sleep()
            if self._stopped():
                return False
            if progress.finished:
                return True
            if log:
                log(f"[{node.name}] 第 {restart + 1} 次未完成，重试 {self.max_restarts - restart} 次")
            start_time = 1
        return False

    def close(self) -> None:
        for session in (self.session, self._login_session):
            try:
                session.close()
            except Exception:
                pass


platforms.register("yinghua", lambda account, options: YingHuaAdapter(account, options))

__all__ = ["YingHuaAdapter", "default_solver"]
