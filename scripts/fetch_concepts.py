# -*- coding: utf-8 -*-
"""全量概念板块：东财概念列表 + 成分股 → concept_member / concept_daily
注意：抓取期间不长期占用 DuckDB（只在写批次时短连接），避免锁库
"""
from __future__ import annotations

import sys
import os
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402
import feed   # noqa: E402


def save_rows(rows):
    if not rows:
        return
    con = store.connect()
    store.init_schema(con)
    df = pd.DataFrame(rows).drop_duplicates()
    store.upsert(con, "concept_member", df, ["theme", "code"])
    con.close()


def get_boards(retries=20):
    for i in range(retries):
        try:
            b = feed.boards("gn", ttl=0)
            if len(b) > 200 and (b.get("数据源").iloc[0] == "东财"):
                return b
        except Exception as e:  # noqa: BLE001
            print("boards retry", i, str(e)[:40], flush=True)
        print(f"等待东财恢复… 第{i+1}次", flush=True)
        time.sleep(60)
    return None


def main():
    con = store.connect()
    store.init_schema(con)
    con.execute("CREATE TABLE IF NOT EXISTS concept_member (theme VARCHAR, code VARCHAR)")
    done = set(con.execute("SELECT DISTINCT theme FROM concept_member").df()["theme"])
    con.close()
    print("已抓概念:", len(done), flush=True)

    b = get_boards()
    if b is None:
        print("东财概念列表仍不可用，退出", flush=True)
        return
    print("概念数:", len(b), flush=True)

    rows = []
    for i, r in b.iterrows():
        name, code = r["板块名称"], r["板块代码"]
        if name in done:
            continue
        try:
            mem = feed.board_members(code, ttl=0)
            if mem.empty:
                continue
            for c in mem["代码"].tolist():
                rows.append({"theme": name, "code": c})
        except Exception as e:  # noqa: BLE001
            print("  fail", name, str(e)[:40], flush=True)
            time.sleep(20)
            continue
        if len(rows) >= 800:
            save_rows(rows); rows = []
            print(f"  {i+1}/{len(b)} 已存", flush=True)
        time.sleep(0.5)
    save_rows(rows)

    con = store.connect()
    n = con.execute("SELECT count(DISTINCT theme) FROM concept_member").fetchall()[0][0]
    print("concept_member 主题数:", n, flush=True)
    con.execute("""
        CREATE OR REPLACE TABLE concept_daily AS
        SELECT b.date, cm.theme, median(b.pct) AS ret,
               count(*) FILTER (WHERE z.is_zt) AS zt
        FROM bar_daily b
        JOIN concept_member cm ON b.code = cm.code
        LEFT JOIN zt_derived z ON b.code = z.code AND b.date = z.date
        GROUP BY 1, 2
    """)
    print("concept_daily:", con.execute("SELECT count(*) FROM concept_daily").fetchall()[0][0], flush=True)
    con.close()


if __name__ == "__main__":
    main()
