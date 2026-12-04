"""统一异常与错误码。

适配器抛本模块定义的异常，引擎和 CLI 按错误码归类展示，
新平台接进来时无需改引擎/终端的异常处理。
"""

from __future__ import annotations

from enum import IntEnum


class ErrorCode(IntEnum):
    UNKNOWN = 0
    NETWORK = 1
    API = 2
    BAD_CREDENTIALS = 3
    STUDY = 4


class MoocError(Exception):
    """所有平台适配器异常的基类。"""

    def __init__(self, message: str, code: ErrorCode = ErrorCode.UNKNOWN) -> None:
        super().__init__(message)
        self.code = code


class NetworkError(MoocError):
    def __init__(self, message: str) -> None:
        super().__init__(message, ErrorCode.NETWORK)


class ApiError(MoocError):
    def __init__(self, message: str, code: ErrorCode = ErrorCode.API) -> None:
        super().__init__(message, code)


class InvalidCredentialsError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(message, ErrorCode.BAD_CREDENTIALS)


class StudyError(MoocError):
    def __init__(self, message: str) -> None:
        super().__init__(message, ErrorCode.STUDY)


__all__ = [
    "ErrorCode", "MoocError", "NetworkError", "ApiError",
    "InvalidCredentialsError", "StudyError",
]
