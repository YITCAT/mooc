"""平台适配器注册中心。

新增平台只需写一个实现 PlatformAdapter 的模块，在这里 import 并注册，
引擎与终端无需改动。
"""

from __future__ import annotations

from typing import Callable, Dict

from ..models import Account, PlatformAdapter

_REGISTRY: Dict[str, Callable[[Account, dict], PlatformAdapter]] = {}


def register(name: str, factory: Callable[[Account, dict], PlatformAdapter]) -> None:
    """注册平台。factory(account, options) -> adapter。"""
    _REGISTRY[name] = factory


def create(name: str, account: Account, options: dict) -> PlatformAdapter:
    if name not in _REGISTRY:
        raise KeyError(f"未知平台: {name}；已注册: {', '.join(_REGISTRY) or '(无)'}")
    return _REGISTRY[name](account, options)


def available() -> list[str]:
    return sorted(_REGISTRY)


# 注册内置平台
from . import yinghua  # noqa: E402,F401

__all__ = ["register", "create", "available"]
