"""账号读取：直接从 xlsx 读取，不生成 config.json。

xlsx 表头（兼容常见别名）：序号 / 学号 / 姓名 / 登录密码。
密码列已由提供方填好（形如 ``a111220``），直接使用，不再自行拼接。
"""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

DEFAULT_ACCOUNTS_FILE = "账号密码.xlsx"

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
