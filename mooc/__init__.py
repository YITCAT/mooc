"""mooc — YITCAT 刷课助手。

面向个人自用：每个平台一个账号、串行执行、多平台适配器架构。
内置英华学堂适配器；新增平台只需实现 PlatformAdapter 并注册。
数据与断点统一存一个 JSON 文件，终端用 Rich 面板展示。
"""

__version__ = "4.0.0"
__author__ = "Jay"

__all__ = ["__version__", "__author__"]
