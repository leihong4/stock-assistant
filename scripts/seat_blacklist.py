# -*- coding: utf-8 -*-
"""砸盘王席位识别（R36）

定义：
  席位买入上榜 n_buy 次；次日该股收益 <= -2% 记一次「砸盘」
  砸盘率 >= 55% 且 砸盘次数 >= 3 → 标记「砸盘王」，有效期 90 天（自最后一次砸盘）
  从良：标记后该席位再买入、次日收益 >= +2% 记「承接住」；连续 2 次 或 60 天无砸盘 → 降档
  应用：当日龙虎榜出现被标记席位且净买 > 0 → 该股评分 -8，界面标「砸盘王在榜」

用法：
    python seat_blacklist.py                 # 重算标记并打印 Top
    python seat_blacklist.py --penalty 2026-11-23   # 看某日哪些票要吃罚分
"""
from __future__ import annotations

import argparse
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS seat_tag (
    seat VARCHAR PRIMARY KEY, tag VARCHAR,
    n_buy INT, n_dump INT, dump_ratio DOUBLE,
    last_dump DATE, n_good INT, last_good DATE,
    updated_at TIMESTAMP
)
"""


def compute(con) -> pd.DataFrame:
    df = con.execute("""
        WITH s AS (
            SELECT date, code, seat, net FROM lhb_seat
            WHERE side='买入' AND net > 0
        ),
        nxt AS (
            SELECT s.date, s.code, s.seat, s.net,
                   (SELECT b2.close FROM bar_daily b2
                    WHERE b2.code = s.code AND b2.date > s.date
                    ORDER BY b2.date LIMIT 1) AS next_close,
                   (SELECT b3.close FROM bar_daily b3
                    WHERE b3.code = s.code AND b3.date = s.date) AS close_t
            FROM s
        )
        SELECT seat, date, code, net,
               CASE WHEN close_t > 0 AND next_close IS NOT NULL
                    THEN (next_close/close_t - 1) * 100 END AS ret_next
        FROM nxt
    """).df()
    if df.empty:
        return df
    df = df.dropna(subset=["ret_next"])
    df["dump"] = df["ret_next"] <= -2
    df["good"] = df["ret_next"] >= 2

    rows = []
    for seat, g in df.groupby("seat"):
        n_buy = len(g)
        n_dump = int(g["dump"].sum())
        ratio = n_dump / n_buy if n_buy else 0
        last_dump = g.loc[g["dump"], "date"].max() if n_dump else None
        after = g[g["date"] > last_dump] if last_dump is not None else g.iloc[0:0]
        n_good = int(after["good"].sum())
        last_good = g.loc[g["good"], "date"].max() if g["good"].any() else None
        tag = ""
        if n_dump >= 3 and ratio >= 0.55:
            tag = "砸盘王"
            if n_good >= 2:
                tag = "观察"          # 连续承接住 → 降档
        rows.append({"seat": seat, "tag": tag, "n_buy": n_buy, "n_dump": n_dump,
                     "dump_ratio": round(ratio, 3),
                     "last_dump": last_dump, "n_good": n_good, "last_good": last_good})
    res = pd.DataFrame(rows)
    res["updated_at"] = pd.Timestamp.now()
    return res.sort_values(["tag", "dump_ratio", "n_dump"], ascending=[True, False, False])


def save(con, df: pd.DataFrame):
    con.execute(DDL)
    if df.empty:
        return
    con.execute("DELETE FROM seat_tag")
    con.register("_t", df[["seat", "tag", "n_buy", "n_dump", "dump_ratio",
                           "last_dump", "n_good", "last_good", "updated_at"]])
    con.execute("INSERT INTO seat_tag SELECT * FROM _t")
    con.unregister("_t")


def penalty(con, date: str) -> pd.DataFrame:
    """某日因砸盘王在榜而应扣分的股票"""
    return con.execute("""
        SELECT s.code, s.seat, s.net, t.tag, t.dump_ratio, t.last_dump
        FROM lhb_seat s JOIN seat_tag t ON s.seat = t.seat
        WHERE s.date = ? AND s.side='买入' AND s.net > 0 AND t.tag = '砸盘王'
        ORDER BY s.net DESC
    """, [date]).df()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--penalty", default="")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()
    con = store.connect()
    try:
        if a.penalty:
            df = penalty(con, a.penalty)
            if df.empty:
                print(f"{a.penalty} 没有砸盘王在榜")
            else:
                print(df.round(3).to_string(index=False))
            return 0
        res = compute(con)
        if res.empty:
            print("lhb_seat 为空，先跑 fetch_seats.py")
            return 1
        save(con, res)
        bad = res[res["tag"] == "砸盘王"]
        print(f"席位 {len(res)} 个，砸盘王 {len(bad)} 个")
        print(bad.head(a.top)[["seat", "n_buy", "n_dump", "dump_ratio", "last_dump"]]
              .round(2).to_string(index=False))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
