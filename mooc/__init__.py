"""mooc — 精简版英华学堂刷课工具。

设计原则：
* 账号直接来自 xlsx，不再生成/维护 config.json。
* 一个账号 = 一个线程，账号内课程与节点全部串行；账号之间并行。
* 没有 rich 面板、没有 Web 服务、没有动画、没有多层线程池。
* 复用 .moocpy-state.json 做 24h 断点续传。
"""

__version__ = "3.0.0"
__author__ = "Jay"

__all__ = ["__version__", "__author__"]
