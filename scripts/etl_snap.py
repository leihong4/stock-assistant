# -*- coding: utf-8 -*-
"""全市场当日日K落库（腾讯批量快照，60 只/请求，约 93 请求）

背景：etl.py --days N 的日K只抓「涨跌停池 + 龙虎榜」里的股票（约 1,200 只），
其余股票最新 K 线停在上一次全市场回填日。scan.py 取「每只股票 <= 目标日 的最后
一根 K 线」，不会报错，于是约 3/4 标的静默沿用旧数据参与排名
（2026-11-23 实测：4,984 个候选里只有 1,239 只有当日数据）。

数据源优先级：东财全A快照（限流时自动放弃）→ 腾讯批量报价。

用法：
    python etl_snap.py                # 用库里的 stk_meta 全量代码
    python etl_snap.py --limit 300    # 只跑前 N 只（自测）
"""
from __future__ import annotations

import argparse
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402
import feed   # noqa: E402


def from_eastmoney():
    try:
        snap = feed.spot_all_em(ttl=0)
    except Exception:  # noqa: BLE001
        return None
    if snap.empty or len(snap) < 3000:
        return None
    df = pd.DataFrame({
        "code": snap["代码"], "name": snap["名称"],
        "open": pd.to_numeric(snap["今开"], errors="coerce"),
        "high": pd.to_numeric(snap["最高"], errors="coerce"),
        "low": pd.to_numeric(snap["最低"], errors="coerce"),
        "close": pd.to_numeric(snap["现价"], errors="coerce"),
        "volume": pd.to_numeric(snap["成交量"], errors="coerce"),
        "amount": pd.to_numeric(snap["成交额"], errors="coerce"),
        "pct": pd.to_numeric(snap["涨跌幅"], errors="coerce"),
        "turnover": pd.to_numeric(snap["换手率"], errors="coerce"),
        "float_mv": pd.to_numeric(snap["流通市值"], errors="coerce"),
    })
    df["source"] = "东财快照"
    return df


def from_tencent(codes):
    q = feed.quote(codes)
    if q.empty:
        return None
    df = pd.DataFrame({
        "code": q["代码"], "name": q["名称"],
        "open": pd.to_numeric(q["今开"], errors="coerce"),
        "high": pd.to_numeric(q["最高"], errors="coerce"),
        "low": pd.to_numeric(q["最低"], errors="coerce"),
        "close": pd.to_numeric(q["现价"], errors="coerce"),
        "volume": pd.to_numeric(q["成交量手"], errors="coerce"),
        "amount": pd.to_numeric(q["成交额万"], errors="coerce") * 1e4,
        "pct": pd.to_numeric(q["涨跌幅"], errors="coerce"),
        "turnover": pd.to_numeric(q["换手率"], errors="coerce"),
        "float_mv": pd.to_numeric(q["流通市值亿"], errors="coerce") * 1e8,
    })
    df["source"] = "腾讯快照"
    return df


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    con = store.connect()
    try:
        codes = con.execute("SELECT code FROM stk_meta ORDER BY code").df()["code"].tolist()
    finally:
        con.close()
    if not codes:
        print("stk_meta 为空，先跑 etl.py --only meta")
        return 1
    if a.limit:
        codes = codes[:a.limit]

    df = from_eastmoney()
    src = "东财"
    if df is None:
        df = from_tencent(codes)
        src = "腾讯"
    if df is None or df.empty:
        print("两个源都拿不到快照，退出")
        return 1

    date = a.date or pd.Timestamp.now().strftime("%Y-%m-%d")
    before = len(df)
    name_df = df[["code", "name"]].dropna(subset=["name"]).drop_duplicates("code") if "name" in df.columns else None
    df = df.dropna(subset=["close"])
    df = df[(df["close"] > 0) & (df["volume"] > 0)]          # 剔除停牌/无成交
    df = df.drop_duplicates("code")
    df["date"] = pd.to_datetime(date).date()
    df["adj_factor"] = 1.0
    df = df[["code", "date", "open", "high", "low", "close", "volume", "amount",
             "pct", "turnover", "float_mv", "adj_factor", "source"]]

    con = store.connect()
    try:
        store.init_schema(con)
        n = store.upsert(con, "bar_daily", df, ["code", "date"])
        # 同步名称：industry_map.py 曾以 name=NULL 插入约 2,400 条，页面上显示成纯代码
        if name_df is not None and len(name_df):
            meta = name_df.copy()
            meta["updated_at"] = pd.Timestamp.now()
            store.merge_preserve(con, "stk_meta", meta, ["code"], protected=["industry"])
        had = con.execute("SELECT count(*) FROM bar_daily WHERE date=?", [df["date"].iloc[0]]).fetchone()[0]
        named = con.execute("SELECT count(*) FROM stk_meta WHERE name IS NOT NULL").fetchone()[0]
    finally:
        con.close()
    print(f"{date} {src} {before} 只 → 有效 {len(df)} 只，写入 {n} 行；库内该日合计 {had} 行；有名称 {named} 只")
    return 0


if __name__ == "__main__":
    sys.exit(main())
