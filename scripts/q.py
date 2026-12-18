# -*- coding: utf-8 -*-
"""临时查询小工具：SQL 从标准输入读（UTF-8），结果打印。
   用法：Get-Content q.sql -Encoding UTF8 | python scripts/q.py
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import duckdb  # noqa: E402
from settings import DB_PATH  # noqa: E402

con = duckdb.connect(DB_PATH, read_only=True)
sql = sys.stdin.read().strip().rstrip(";")
for stmt in [s for s in sql.split(";;") if s.strip()]:
    try:
        df = con.execute(stmt).df()
        print(df.to_string(index=False) if len(df) else "(0 rows)")
    except Exception as e:  # noqa: BLE001
        print("ERR:", e)
con.close()
