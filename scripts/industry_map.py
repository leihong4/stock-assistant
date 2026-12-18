# -*- coding: utf-8 -*-
"""
行业映射：用新浪 49 个行业板块建立 code -> 行业（覆盖全市场）
写入 stk_meta.industry（已有值不覆盖，除非 --force）
用法：python industry_map.py
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402
import store  # noqa: E402


def main(force: bool = False):
    con = store.connect()
    store.init_schema(con)
    boards = feed.sina_boards("hy")
    print(f"新浪行业 {len(boards)} 个", flush=True)
    rows = []
    for i, r in boards.iterrows():
        node, name = r["板块代码"], r["板块名称"]
        try:
            mem = feed.sina_board_members(node, max_pages=6)
            if mem.empty:
                continue
            mem["industry"] = name
            rows.append(mem[["代码", "industry"]])
        except Exception as e:  # noqa: BLE001
            print(f"  {name} 失败 {str(e)[:40]}", flush=True)
        time.sleep(0.15)
        if (i + 1) % 10 == 0:
            print(f"  进度 {i+1}/{len(boards)}", flush=True)
    if not rows:
        print("无数据")
        return
    m = pd.concat(rows, ignore_index=True).rename(columns={"代码": "code"})
    m = m.drop_duplicates("code", keep="first")   # 新浪行业间有重叠，保留首个

    if force:
        con.execute("UPDATE stk_meta SET industry = NULL")
    # 只更新缺失或空行业
    con.register("_ind", m)
    con.execute("""
        UPDATE stk_meta SET industry = _ind.industry
        FROM _ind
        WHERE stk_meta.code = _ind.code
          AND (stk_meta.industry IS NULL OR stk_meta.industry = '')
    """)
    # 补上还没进 stk_meta 的代码
    con.execute("""
        INSERT INTO stk_meta (code, name, board, industry, updated_at)
        SELECT _ind.code, NULL, substr(_ind.code,1,2), _ind.industry, now()
        FROM _ind
        WHERE _ind.code NOT IN (SELECT code FROM stk_meta)
    """)
    con.unregister("_ind")
    n = con.execute("SELECT count(*) FROM stk_meta WHERE industry IS NOT NULL").fetchone()[0]
    print(f"stk_meta 有行业的: {n}")
    print(con.execute("""
        SELECT industry, count(*) n FROM stk_meta WHERE industry IS NOT NULL
        GROUP BY 1 ORDER BY n DESC LIMIT 10
    """).df().to_string(index=False))
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    main(a.force)
