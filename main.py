#!/usr/bin/env python3
"""mooc — 精简版英华学堂刷课工具入口。

常用（短选项为主）：
    python main.py                     # 读 账号密码.xlsx，全部账号开刷
    python main.py -w 30               # 30 个账号并行（账号内仍串行）
    python main.py -l 20260021001      # 优先刷指定学号
    python main.py -d                  # 只列账号，不登录不刷课
"""
from mooc.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
