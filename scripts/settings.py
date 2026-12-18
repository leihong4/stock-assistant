# -*- coding: utf-8 -*-
"""全局配置：**唯一允许出现"本机路径"的地方**。

其他脚本一律 `from settings import BASE, DB_PATH, PYTHON`，不要再写死盘符。
换机器只改这里，或设环境变量：
    SA_HOME    项目根目录
    SA_DB_PATH 数据库文件
    SA_PYTHON  解释器
"""
from __future__ import annotations

import os
import sys

BASE = os.environ.get("SA_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("SA_DB_PATH") or os.path.join(BASE, "db", "market.duckdb")
DB_DIR = os.path.dirname(DB_PATH)
PYTHON = os.environ.get("SA_PYTHON") or sys.executable
PYTHONW = PYTHON.replace("python.exe", "pythonw.exe") if "python.exe" in PYTHON else PYTHON
LOG_DIR = os.path.join(BASE, "db")
CACHE_DIR = os.path.join(BASE, "data", "cache")
