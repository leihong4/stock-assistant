# -*- coding: utf-8 -*-
"""二波结构体检：一波 → 盘整 → 突破，三段量化。

用法：
    python scripts/two_wave.py sz301313 sh688489 bj920092 --days 60

对每只票，在最近 N 个交易日里定位：
  ① 起点 = 区间最低价；② 一波顶 = 起点之后最高价；③ 盘整 = 顶之后到现在
输出：一波涨幅/天数、盘整振幅/缩量比、是否突破、突破日量能、当前距顶回撤。

只读，不写库。
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402


def analyze(con, code: str, days: int) -> dict | None:
    df = con.execute("""
        SELECT date, open, high, low, close, pct, amount, turnover
        FROM bar_daily WHERE code = ? ORDER BY date DESC LIMIT ?
    """, [code, days]).df()
    if df.empty or len(df) < 10:
        return None
    df = df.iloc[::-1].reset_index(drop=True)

    i_low = df["low"].idxmin()
    base_low = df.loc[i_low, "low"]
    base_date = df.loc[i_low, "date"]

    after = df.loc[i_low:]
    i_peak = after["high"].idxmax()
    peak = df.loc[i_peak, "high"]
    peak_date = df.loc[i_peak, "date"]

    cons = df.loc[i_peak + 1:] if i_peak + 1 < len(df) else df.iloc[0:0]
    last = df.iloc[-1]

    wave = {
        "code": code,
        "base_date": str(base_date), "base_low": round(float(base_low), 2),
        "peak_date": str(peak_date), "peak": round(float(peak), 2),
        "wave1_gain": round(float(peak / base_low - 1) * 100, 1),
        "wave1_days": int(i_peak - i_low),
        "cons_days": int(len(cons)),
        "cons_amp": round(float((cons["high"].max() - cons["low"].min()) / cons["low"].min() * 100), 1) if len(cons) else None,
        "cons_vol_shrink": round(float(cons["amount"].mean() / df.loc[i_low:i_peak, "amount"].mean()), 2) if len(cons) and df.loc[i_low:i_peak, "amount"].mean() > 0 else None,
        "last_close": round(float(last["close"]), 2),
        "last_pct": round(float(last["pct"]), 2),
        "drawdown": round(float(last["close"] / peak - 1) * 100, 1),
        "breakout": bool(len(cons) > 0 and last["close"] > cons["high"].max()),
        "cons_high": round(float(cons["high"].max()), 2) if len(cons) else None,
        "vol_vs_cons": round(float(last["amount"] / cons["amount"].mean()), 2) if len(cons) and cons["amount"].mean() > 0 else None,
        "turn_last": round(float(last["turnover"]), 2) if last["turnover"] == last["turnover"] else None,
        "amt_last_yi": round(float(last["amount"]) / 1e8, 2) if last["amount"] == last["amount"] else None,
    }
    return wave


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="+")
    ap.add_argument("--days", type=int, default=60)
    a = ap.parse_args()

    con = store.connect(read_only=True)
    try:
        rows = [r for r in (analyze(con, c, a.days) for c in a.codes) if r]
    finally:
        con.close()

    if not rows:
        print("无数据")
        return 1
    import pandas as pd
    df = pd.DataFrame(rows)
    show = df[["code", "wave1_gain", "wave1_days", "cons_days", "cons_amp",
                "cons_vol_shrink", "drawdown", "breakout", "vol_vs_cons", "amt_last_yi"]]
    print(show.to_string(index=False))
    print()
    for r in rows:
        print(f"{r['code']}: 起点 {r['base_date']} {r['base_low']} → 顶 {r['peak_date']} {r['peak']}"
              f"（+{r['wave1_gain']}%，{r['wave1_days']}日）；盘整上沿 {r['cons_high']}，"
              f"现价 {r['last_close']}（{r['last_pct']:+}%），距顶 {r['drawdown']}%，突破={r['breakout']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
