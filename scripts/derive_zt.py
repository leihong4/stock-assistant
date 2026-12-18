# -*- coding: utf-8 -*-
"""
从日线推导涨跌停（不依赖东财涨停池，可覆盖任意历史）
规则：
  主板 ±10%、创业板/科创板 ±20%、北交所 ±30%
  ST：主板 ±5%（创业板/科创板 ST 仍 20%）
  涨停价 = round(前收 × (1+r), 2)；判定用「价格贴近」为主、「涨幅贴近」兜底（兼容前复权数据）
派生：
  is_zt 涨停 / is_dt 跌停 / is_yizi 一字板 / is_zb 炸板 / lbc 连板数
用法：
  python derive_zt.py --build
  python derive_zt.py --check 2026-11-02 2026-11-20   # 与东财池子对账
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

RULES = [0.05, 0.10, 0.20, 0.30]


def board_rule(code: str) -> float:
    c = code[2:]
    if code.startswith("bj"):
        return 0.30
    if c.startswith(("30", "68")):
        return 0.20
    return 0.10


def build(con, days: int | None = None):
    """days=None 全量重建（内存峰值约 3.6GB / 28s）；
    days=N 只重算最近 N 个交易日（多取 10 个自然日做 prev_close 缓冲），
    内存和耗时都降到十几分之一，适合每日收盘后的自动任务。"""
    since = None
    if days:
        rows = con.execute(
            "SELECT DISTINCT date FROM bar_daily ORDER BY date DESC LIMIT ?", [days]).fetchall()
        if not rows:
            print("bar_daily 为空"); return None
        since = pd.Timestamp(min(r[0] for r in rows))
        guard = since - pd.Timedelta(days=20)
        df = con.execute("""
            SELECT b.code, b.date, b.open, b.high, b.low, b.close, b.volume, b.pct, b.source,
                   m.name
            FROM bar_daily b LEFT JOIN stk_meta m ON b.code = m.code
            WHERE b.date >= ?
            ORDER BY b.code, b.date
        """, [guard.date()]).df()
    else:
        df = con.execute("""
            SELECT b.code, b.date, b.open, b.high, b.low, b.close, b.volume, b.pct, b.source,
                   m.name
            FROM bar_daily b LEFT JOIN stk_meta m ON b.code = m.code
            ORDER BY b.code, b.date
        """).df()
    df["date"] = pd.to_datetime(df["date"])
    df["prev_close"] = df.groupby("code")["close"].shift(1)
    df = df[df["prev_close"].notna()].copy()

    r = df["code"].map(board_rule)
    is_st = df["name"].fillna("").str.startswith(("ST", "*ST"))
    # ST 只在主板降到 5%（双创 ST 仍 20%）
    r = np.where(is_st & (r == 0.10), 0.05, r)
    df["rule"] = r

    # 交易所是「四舍五入」（half-up），numpy 的 round 是银行家舍入（half-even），必须自己算
    def _round2(x):
        return np.floor(np.asarray(x, dtype=float) * 100 + 0.5) / 100

    lp = _round2(df["prev_close"].values * (1 + df["rule"].values))
    # 北交所出现过 30% 涨停价「向下取整」的个例（920489），两种舍入都接受
    lp_floor = np.floor(df["prev_close"].values * (1 + df["rule"].values) * 100) / 100
    dp = _round2(df["prev_close"].values * (1 - df["rule"].values))
    df["limit_price"] = lp
    df["dt_price"] = dp

    # 不复权数据用「价格精确等于涨停价」判断（容差半个价位）；
    # 前复权数据价格经过复权，改用「涨幅贴近」判断（复权不改变涨跌幅）。
    is_qfq = df["source"].fillna("").str.contains("qfq").values
    price_zt = (np.abs(df["close"].values - lp) < 0.005) | \
               ((df["rule"].values == 0.30) & (np.abs(df["close"].values - lp_floor) < 0.005))
    pct_zt = np.abs(df["pct"].values - df["rule"].values * 100) <= 0.15
    df["is_zt"] = np.where(is_qfq, price_zt | pct_zt, price_zt)
    df["zt_method"] = np.where(price_zt, "price", np.where(pct_zt, "pct", ""))

    price_dt = np.abs(df["close"].values - dp) < 0.005
    pct_dt = np.abs(df["pct"].values + df["rule"].values * 100) <= 0.15
    df["is_dt"] = np.where(is_qfq, price_dt | pct_dt, price_dt)

    df["is_yizi"] = df["is_zt"] & (df["open"].values >= lp - 0.005) & (df["low"].values >= lp - 0.005)
    df["is_zb"] = (df["high"].values >= lp - 0.005) & (~df["is_zt"]) & (~df["is_dt"])

    # 连板：连续涨停天数（当日为1板，次日仍涨停=2板）
    z = df["is_zt"].astype(int).values
    codes = df["code"].values
    lbc = np.zeros(len(df), dtype=int)
    run = 0
    for i in range(len(df)):
        if i > 0 and codes[i] == codes[i - 1] and z[i]:
            run = run + 1 if z[i - 1] else 1
        else:
            run = 1 if z[i] else 0
        lbc[i] = run
    df["lbc"] = lbc

    out = df[["date", "code", "name", "close", "prev_close", "pct", "rule", "limit_price",
              "is_zt", "is_dt", "is_yizi", "is_zb", "lbc", "source"]].copy()
    out["date"] = out["date"].dt.date
    if since is not None:
        # 增量：只替换本次重算的日期，其余历史行保留
        out = out[pd.to_datetime(out["date"]) >= since].copy()
        con.execute("DELETE FROM zt_derived WHERE date >= ?", [since.date()])
        con.register("_v", out)
        con.execute("INSERT INTO zt_derived SELECT * FROM _v")
        con.unregister("_v")
    else:
        con.execute("DROP TABLE IF EXISTS zt_derived")
        con.register("_v", out)
        con.execute("CREATE TABLE zt_derived AS SELECT * FROM _v")
        con.unregister("_v")
    n_zt = int(out["is_zt"].sum())
    n_dt = int(out["is_dt"].sum())
    n_zb = int(out["is_zb"].sum())
    days = out["date"].nunique()
    print(f"zt_derived: {len(out):,} 行 / {days} 个交易日 / 涨停 {n_zt:,} / 跌停 {n_dt:,} / 炸板 {n_zb:,}")
    print(out[out.is_zt].groupby(pd.to_datetime(out['date']).dt.to_period('M')).size().to_string())
    return out


def check(con, d1: str, d2: str):
    pool = con.execute("""
        SELECT DISTINCT date, code FROM zt_pool WHERE date BETWEEN ? AND ?
    """, [d1, d2]).df()
    pool["date"] = pd.to_datetime(pool["date"]).dt.date
    der = con.execute("""
        SELECT date, code, is_zt FROM zt_derived WHERE is_zt AND date BETWEEN ? AND ?
    """, [d1, d2]).df()
    der["date"] = pd.to_datetime(der["date"]).dt.date
    P = set(map(tuple, pool[["date", "code"]].values))
    D = set(map(tuple, der[["date", "code"]].values))
    inter = P & D
    print(f"池子 {len(P)} 条 / 推导 {len(D)} 条 / 交集 {len(inter)}")
    print(f"  召回率（池子被日线推到）: {len(inter)/max(len(P),1):.1%}")
    print(f"  精确率（推导被池子确认）: {len(inter)/max(len(D),1):.1%}")
    miss = sorted(P - D)[:10]
    extra = sorted(D - P)[:10]
    print("  池子有、日线没推到：", miss)
    print("  日线推到、池子没有：", extra)
    # 抽样核对涨停价
    print("\n抽样（涨停价 vs 收盘价）：")
    print(con.execute("""
        SELECT d.date, d.code, d.name, d.prev_close, d.rule, d.limit_price, d.close, d.pct
        FROM zt_derived d WHERE d.is_zt AND d.date = '2026-11-20'
        ORDER BY d.pct DESC LIMIT 5
    """).df().to_string(index=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--days", type=int, default=0, help="只重算最近 N 个交易日（0=全量）")
    ap.add_argument("--check", nargs=2, metavar=("FROM", "TO"))
    a = ap.parse_args()
    con = store.connect()
    if a.build:
        build(con, a.days or None)
    if a.check:
        check(con, a.check[0], a.check[1])
    con.close()
