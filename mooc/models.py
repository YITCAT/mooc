"""跨平台的领域模型与适配器协议。

适配器把各平台返回的课程/节点/进度统一成这里的数据结构，
引擎只依赖这些类型和 Protocol，不依赖任何具体平台。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class Account:
    """一个平台一个账号。username 在平台内唯一。"""

    username: str
    password: str
    name: str = ""


@dataclass(frozen=True)
class Course:
    id: str
    name: str
    progress: float = 0.0       # 0-1
    state: int = 0

    @property
    def finished(self) -> bool:
        return self.progress >= 1.0

    @property
    def closed(self) -> bool:
        return self.state == 2


@dataclass(frozen=True)
class Node:
    id: str
    name: str
    index: int = 0


@dataclass
class Progress:
    finished: bool = False
    percent: float = 0.0      # 0-100
    duration: int = 0         # 视频总时长（秒）


@dataclass
class StudyStats:
    nodes: int = 0
    finished: int = 0
    skipped: int = 0
    failed: int = 0


@dataclass
class RunRecord:
    """一轮运行的汇总。"""

    id: int
    platform: str
    started_at: float
    finished_at: float = 0.0
    status_counts: dict[str, int] = field(default_factory=dict)
    interrupted: bool = False


@dataclass
class AccountLine:
    """终端一行所需的展示数据（引擎产生，Console 渲染）。"""

    username: str
    name: str
    status: str
    detail: str = ""


# --------------------------------------------------------------------------- #
# 适配器协议
# --------------------------------------------------------------------------- #
@runtime_checkable
class PlatformAdapter(Protocol):
    """所有刷课平台必须实现的统一接口。"""

    name: str                 # 平台标识，如 "yinghua"
    display_name: str         # 中文名，如 "英华学堂"

    def login(self) -> None:
        """登录；失败抛 InvalidCredentialsError / NetworkError / ApiError。"""
        ...

    def get_courses(self) -> list[Course]:
        """返回课程列表。"""
        ...

    def get_nodes(self, course: Course) -> list[Node]:
        """返回课程下的可刷节点。"""
        ...

    def get_progress(self, node: Node) -> Progress:
        """查询节点真实进度（服务端真值）。"""
        ...

    def resume_point(self, node: Node) -> tuple[bool, int]:
        """返回 (已完成, 起始 study_time)；服务端真值判断。"""
        ...

    def study_node(self, node: Node, start_time: int, log) -> bool:
        """把节点刷到完成，返回是否完成。log 回调用于上报进度文本。"""
        ...

    def close(self) -> None:
        """释放会话资源。"""
        ...


__all__ = [
    "Account", "Course", "Node", "Progress", "StudyStats", "RunRecord",
    "AccountLine", "PlatformAdapter",
]
