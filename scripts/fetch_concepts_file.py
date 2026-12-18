# -*- coding: utf-8 -*-
"""抓东财概念成分 → data/cache/concept_member.csv（可续传，**不写库**）

为什么先落文件不落库：盘中引擎每 30 秒要写 DuckDB，单写者，抢锁会把引擎搞挂
（11-27 已实测过一次）。所以抓取阶段只写 CSV，收盘后由 load_concepts.py 一次性导入。

用法：python scripts/fetch_concepts_file.py
      （中断了直接重跑，已抓的题材会跳过）
"""
from __future__ import annotations

import csv
import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "cache", "concept_member.csv")


def load_done():
    done = {}
    if not os.path.exists(OUT):
        return done
    with open(OUT, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            done.setdefault(r["theme"], 0)
            done[r["theme"]] += 1
    return done


def main():
    done = load_done()
    print("已抓题材:", len(done), flush=True)

    b = None
    for i in range(12):
        try:
            b = feed.boards("gn", ttl=0)
            if b is not None and len(b) > 150 and str(b.get("数据源").iloc[0]).startswith("东财"):
                break
            print("概念列表降级到非东财，等待重试", i + 1, flush=True)
        except Exception as e:  # noqa: BLE001
            print("boards retry", i + 1, str(e)[:60], flush=True)
        time.sleep(45)
    if b is None or not str(b.get("数据源").iloc[0]).startswith("东财"):
        print("东财概念列表不可用，退出（稍后重跑即可续传）", flush=True)
        return 2

    print("概念总数:", len(b), flush=True)
    new_file = not os.path.exists(OUT)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    f = open(OUT, "a", encoding="utf-8", newline="")
    w = csv.writer(f)
    if new_file:
        w.writerow(["theme", "bk", "code"])

    n_new = 0
    fail = 0
    for i, r in b.iterrows():
        name, bk = str(r["板块名称"]), str(r["板块代码"])
        if name in done:
            continue
        try:
            mem = feed.board_members(bk, ttl=0)
            if mem is None or mem.empty:
                fail += 1
                continue
            for c in mem["代码"].tolist():
                w.writerow([name, bk, c])
                n_new += 1
            f.flush()
            print(f"  [{i+1}/{len(b)}] {name} {len(mem)} 只", flush=True)
        except Exception as e:  # noqa: BLE001
            fail += 1
            print("  fail", name, str(e)[:50], flush=True)
            time.sleep(120)          # 东财 push2 是 IP 级限流，硬等，不硬刷
            if fail >= 60:
                print("连续失败过多，先停（重跑可续传）", flush=True)
                break
        time.sleep(0.5)
    f.close()
    print(f"本轮新增 {n_new} 条，失败 {fail} 个题材", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
