"""集中配置与路径常量。

面向个人、每平台一个账号、串行执行——因此数据只需要一个 JSON 文件，
不需要数据库、不需要并发锁。平台相关的默认值也集中在这里，适配器读取，
避免散落魔法数字。
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = "mooc"
DISPLAY_NAME = "YITCAT 刷课助手"

# 单一数据文件：账号（每平台一个）+ 断点进度 + 运行历史
DATA_FILE = ".mooc-data.json"

# 日志文件（只写文件，不往终端打，避免污染 Rich 画面）
LOG_DIR = "logs"
LOG_FILE = "mooc.log"

# 英华学堂默认参数（第一个平台适配器）
DEFAULT_BASE_URL = "https://yit.xinghanjjkj.com"
DEFAULT_SCHOOL_ID = 0
DEFAULT_INTERVAL = 10.0          # 心跳间隔（秒）
DEFAULT_STEP = 10                # 每次心跳 studyTime 增量
DEFAULT_MAX_RESTARTS = 3         # 单节点失败重试次数
DEFAULT_TIMEOUT = 15.0           # 请求超时（秒）
LOGIN_TIMEOUT = 6.0              # 登录超时（失败要快）
LOGIN_RETRIES = 1                # 登录重试次数
LOGIN_BACKOFF = 0.1              # 登录退避系数

# 断点记录有效期（秒）：7 天内完成过的节点默认跳过；服务端真值为准时可关闭
RESUME_TTL_SECONDS = 7 * 24 * 60 * 60

# --------------------------------------------------------------------------- #
# 日志（只写文件，不挂 StreamHandler，避免污染 Rich 画面）
# --------------------------------------------------------------------------- #
_logging_ready = False


def setup_logging() -> None:
    """配置文件日志，幂等。"""
    global _logging_ready
    if _logging_ready:
        return
    os.makedirs(LOG_DIR, exist_ok=True)
    handler = RotatingFileHandler(
        os.path.join(LOG_DIR, LOG_FILE), encoding="utf-8",
        maxBytes=2 * 1024 * 1024, backupCount=3,
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
    ))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    _logging_ready = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"{APP_NAME}.{name}")


__all__ = [
    "setup_logging", "get_logger",
    "APP_NAME", "DISPLAY_NAME", "DATA_FILE", "LOG_DIR", "LOG_FILE",
    "DEFAULT_BASE_URL", "DEFAULT_SCHOOL_ID", "DEFAULT_INTERVAL", "DEFAULT_STEP",
    "DEFAULT_MAX_RESTARTS", "DEFAULT_TIMEOUT", "LOGIN_TIMEOUT", "LOGIN_RETRIES",
    "LOGIN_BACKOFF", "RESUME_TTL_SECONDS",
]
