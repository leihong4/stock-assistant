# -*- coding: utf-8 -*-
"""抓龙虎榜「营业部明细」（谁买的），用于识别「砸盘王」席位

数据源：akshare → 东财 datacenter（不走 push2，不受行情限流影响）
粒度：每只票每个上榜日 5 个买入席位（东财只给前五）

用法：
    python fetch_seats.py                 # 抓 lhb 表里全部日期（可断点续跑）
    python fetch_seats.py --days 60       # 只抓最近 60 个自然日上榜的
    python fetch_seats.py --limit 50      # 调试：只抓 50 个股票日
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS lhb_seat (
    date DATE, code VARCHAR, seat VARCHAR, side VARCHAR,
    buy DOUBLE, sell DOUBLE, net DOUBLE,
    PRIMARY KEY (date, code, seat, side)
)
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=0, help="只抓最近 N 个自然日（0=全部）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep", type=float, default=0.25)
    a = ap.parse_args()

    import akshare as ak
    con = store.connect()
    try:
        con.execute(DDL)
        sql = "SELECT DISTINCT date, code FROM lhb"
        params = []
        if a.days:
            sql += " WHERE date >= (SELECT max(date) FROM lhb) - INTERVAL ? DAY"
            params = [a.days]
        sql += " ORDER BY date, code"
        todo = con.execute(sql, params).df()
        done = set()
        try:
            done = {(str(r[0]), r[1]) for r in con.execute(
                "SELECT DISTINCT date, code FROM lhb_seat").fetchall()}
        except Exception:  # noqa: BLE001
            pass
    finally:
        con.close()

    todo = [r for _, r in todo.iterrows()
            if (pd.Timestamp(r["date"]).strftime("%Y-%m-%d"), r["code"]) not in done]
    if a.limit:
        todo = todo[:a.limit]
    print(f"待抓 {len(todo)} 个股票日（已抓 {len(done)}）", flush=True)

    ok, fail = 0, 0
    rows = []
    for i, r in enumerate(todo, 1):
        d, code = r["date"], r["code"]
        ds = pd.Timestamp(d).strftime("%Y%m%d")
        try:
            df = ak.stock_lhb_stock_detail_em(symbol=code[2:], date=ds, flag="买入")
            if df is not None and not df.empty:
                for _, x in df.iterrows():
                    rows.append({
                        "date": pd.Timestamp(d).date(), "code": code,
                        "seat": str(x["交易营业部名称"]).strip(), "side": "买入",
                        "buy": float(x["买入金额"] or 0), "sell": float(x["卖出金额"] or 0),
                        "net": float(x["净额"] or 0),
                    })
                ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            if fail <= 5:
                print(f"  失败 {code} {ds}: {str(e)[:50]}", flush=True)
        if len(rows) >= 300:
            con = store.connect()
            try:
                store.upsert(con, "lhb_seat", pd.DataFrame(rows), ["date", "code", "seat", "side"])
            finally:
                con.close()
            rows = []
        if i % 100 == 0:
            print(f"  进度 {i}/{len(todo)}  成功{ok} 失败{fail}", flush=True)
        time.sleep(a.sleep)

    if rows:
        con = store.connect()
        try:
            store.upsert(con, "lhb_seat", pd.DataFrame(rows), ["date", "code", "seat", "side"])
        finally:
            con.close()
    con = store.connect()
    try:
        n = con.execute("SELECT count(*) FROM lhb_seat").fetchone()[0]
        k = con.execute("SELECT count(DISTINCT seat) FROM lhb_seat").fetchone()[0]
    finally:
        con.close()
    print(f"完成：lhb_seat {n} 行 / {k} 个席位（成功 {ok}，失败 {fail}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
