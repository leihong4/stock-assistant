# -*- coding: utf-8 -*-
"""
全市场日线回填（可断点续跑）
用法：
    python backfill.py --bars 250            # 默认全市场、250个交易日
    python backfill.py --bars 250 --limit 200
    python backfill.py --verify              # 只统计覆盖率
说明：
    - 标的池来自 data/spot_sina_*.csv（最近一次全市场快照），没有则现拉
    - 已入库且行数足够的股票自动跳过（断点续跑）
    - 每 200 只落盘一次，避免内存堆积
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time
from datetime import datetime

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402
import store  # noqa: E402


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def universe() -> list[str]:
    files = sorted(glob.glob(os.path.join(feed.DATA_DIR, "spot_sina_*.csv")))
    if files:
        df = pd.read_csv(files[-1], dtype={"代码": str})
        codes = df["代码"].tolist()
        log(f"标的池：{os.path.basename(files[-1])} / {len(codes)} 只")
    else:
        df = feed.snapshot_all_sina()
        codes = df["代码"].tolist()
        df.to_csv(os.path.join(feed.DATA_DIR, f"spot_sina_{datetime.now():%Y%m%d}.csv"),
                  index=False, encoding="utf-8-sig")
        log(f"标的池：新抓 {len(codes)} 只")
    return [feed.norm(c) for c in codes]


def done_codes(con, min_rows: int) -> set[str]:
    df = con.execute("""
        SELECT code, count(*) n FROM bar_daily GROUP BY code HAVING n >= ?
    """, [min_rows]).df()
    return set(df["code"].tolist())


def backfill(bars: int, limit: int = 0):
    con = store.connect()
    store.init_schema(con)
    codes = universe()
    ok = done_codes(con, int(bars * 0.85))
    todo = [c for c in codes if c not in ok]
    if limit:
        todo = todo[:limit]
    log(f"已完整 {len(ok)} 只，待抓 {len(todo)} 只")

    rows, fail, skip, pending = [], 0, 0, 0
    t0 = time.time()
    for i, c in enumerate(todo, 1):
        try:
            # 腾讯前复权接口被 WAF 501，这里统一用「不复权」+ source 标记；
            # 之前已抓到的 804 只样本股仍是 qfq，个股内部口径一致。
            k = feed._tx_kline(c, "day", bars, "")
            src = "tx_unadj"
            if k.empty or len(k) < 20:
                if feed.norm(c).startswith("bj"):
                    k = feed.sina_daily(c, min(bars, 1023))
                    src = "sina_unadj"
                if k.empty or len(k) < 5:
                    skip += 1
                    continue
            k = k.copy()
            k["code"] = c
            k["source"] = src
            k["pct"] = k["收盘"].pct_change() * 100
            k = k.rename(columns={"日期": "date", "开盘": "open", "最高": "high",
                                  "最低": "low", "收盘": "close", "成交量": "volume"})
            k["amount"] = None
            k["turnover"] = None
            k["float_mv"] = None
            k["adj_factor"] = 1.0
            k["date"] = pd.to_datetime(k["date"]).dt.date
            rows.append(k[["code", "date", "open", "high", "low", "close", "volume",
                           "amount", "pct", "turnover", "float_mv", "adj_factor", "source"]])
        except Exception:  # noqa: BLE001
            fail += 1

        pending += 1
        if pending >= 25:
            store.upsert(con, "bar_daily", pd.concat(rows, ignore_index=True), ["code", "date"])
            rows, pending = [], 0
            rate = i / max(time.time() - t0, 1)
            eta = (len(todo) - i) / max(rate, 0.01) / 60
            log(f"  进度 {i}/{len(todo)} 失败{fail} 跳过{skip} ETA {eta:.0f}分钟")
        time.sleep(0.04)

    if rows:
        store.upsert(con, "bar_daily", pd.concat(rows, ignore_index=True), ["code", "date"])
    log(f"完成：抓取 {len(todo)} 只，失败 {fail}，跳过 {skip}")
    verify(con)
    con.close()


def verify(con=None):
    close = con is None
    con = con or store.connect(read_only=True)
    r = con.execute("""
        SELECT count(DISTINCT code) 股票数, count(*) 行数,
               min(date) 起始, max(date) 截止
        FROM bar_daily
    """).df()
    print(r.to_string(index=False))
    print("最近5日每日覆盖股票数：")
    print(con.execute("""
        SELECT date, count(*) n FROM bar_daily
        WHERE date >= (SELECT max(date) - INTERVAL 7 DAY FROM bar_daily)
        GROUP BY date ORDER BY date DESC
    """).df().to_string(index=False))
    if close:
        con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", type=int, default=250)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--verify", action="store_true")
    a = ap.parse_args()
    if a.verify:
        verify()
    else:
        backfill(a.bars, a.limit)
