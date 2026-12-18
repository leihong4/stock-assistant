# -*- coding: utf-8 -*-
"""概念成分 · 新浪源（东财 push2 被限流时的替代）。

东财 562 个概念要逐个分页 + IP 级限流，跑到第 3 个就断；新浪的 gn/hy 板块接口
不设那套限流，220 个板块几分钟能跑完，口径略粗但能先用。

写 concept_member(theme, code)，按 theme 断点续传，重复跑只补缺的。

用法：
    python scripts/fetch_concepts_sina.py            # 抓全部（概念+行业）
    python scripts/fetch_concepts_sina.py --limit 20 # 先试 20 个
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402
import store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kinds", default="gn,hy")
    ap.add_argument("--sleep", type=float, default=0.3)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    import pandas as pd

    con = store.connect()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS concept_member (theme VARCHAR, code VARCHAR)")
        # INSERT OR REPLACE 需要主键；旧表是无主键建的。空表就重建一次。
        has_pk = con.execute("""
            SELECT count(*) FROM duckdb_constraints()
            WHERE table_name = 'concept_member' AND constraint_type = 'PRIMARY KEY'
        """).fetchone()[0]
        n_old = con.execute("SELECT count(*) FROM concept_member").fetchone()[0]
        if not has_pk and n_old == 0:
            con.execute("DROP TABLE concept_member")
            con.execute("CREATE TABLE concept_member (theme VARCHAR, code VARCHAR, PRIMARY KEY (theme, code))")
        done = set(con.execute("SELECT DISTINCT theme FROM concept_member").df()["theme"])
        print(f"已有主题 {len(done)} 个", flush=True)

        n_theme = n_rows = 0
        for kind in a.kinds.split(","):
            try:
                boards = feed.sina_boards(kind)
            except Exception as e:  # noqa: BLE001
                print(f"[{kind}] 板块列表失败 {type(e).__name__}: {str(e)[:60]}", flush=True)
                continue
            print(f"[{kind}] 板块 {len(boards)} 个", flush=True)
            for i, (_, r) in enumerate(boards.iterrows()):
                if a.limit and n_theme >= a.limit:
                    break
                name, node = str(r["板块名称"]), str(r["板块代码"])
                if name in done:
                    continue
                try:
                    mem = feed.sina_board_members(node, max_pages=10)
                except Exception as e:  # noqa: BLE001
                    print(f"  fail {name} {type(e).__name__}", flush=True)
                    time.sleep(2)
                    continue
                if mem is None or mem.empty:
                    continue
                df = pd.DataFrame({"theme": name, "code": mem["代码"].astype(str)}).drop_duplicates()
                store.upsert(con, "concept_member", df, ["theme", "code"])
                n_theme += 1
                n_rows += len(df)
                if n_theme % 10 == 0:
                    print(f"  [{n_theme}] {name} {len(df)} 只", flush=True)
                time.sleep(a.sleep)
    finally:
        con.close()
    print(f"完成：新增 {n_theme} 个主题 / {n_rows} 条成分", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
