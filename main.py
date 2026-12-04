#!/usr/bin/env python3
"""YITCAT 刷课助手入口。

面向个人、每平台一个账号、串行执行。

    python main.py                       # 交互式启动器（首次会引导配置账号）
    python main.py account add -p yinghua --username 学号 --password 密码
    python main.py account list           # 查看已配置账号
    python main.py run -d                 # 试运行（不登录不写库）
    python main.py stats                  # 查看运行统计
"""
from mooc.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
