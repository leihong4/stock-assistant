# -*- coding: utf-8 -*-
"""统一回测入口（替代 bt_A / bt_A_cmp / bt_modes / bt_modes2 / bt_cmp）

一次遍历所有交易日（每个交易日只算一次 cat_metrics），按模式与版本分别选股，
再用同一套口径评估。加新版本只需在 VARIANTS 里加一行，不用再复制脚本。

口径（防前视，与之前一致）：
  · 特征全部取 T 日及之前；收益从 T+1 开盘算
  · 开仓前提：10cm 高开 ≤4%、20cm/北交 ≤8%，低开 >8% 放弃
  · T+1 一字板视为买不到，剔除

两种买入口径：
  open       T+1 开盘买
  pullback   T+1 盘中回踩到 T 收盘 +2% 以内才成交（买价 = min(开盘, 收盘*1.02)）

用法：
    python bt.py --from 2025-01-01                     # 默认全部模式
    python bt.py --from 2022-01-01 --to 2024-12-31 --modes A,E,F
    python bt.py --modes F --variants F_v1,F_v3
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402
import scan  # noqa: E402

# 模式 -> [(版本标签, 选股函数)]；加新版本在这里加一行
VARIANTS = {
    "A": [("A_v1", scan.pick_A_v1), ("A_v2", scan.pick_A_v2), ("A_v3", scan.pick_A_v3), ("A_v4", scan.pick_A_v4)],
    "B": [("B_v1", lambda d: scan.pick_B_v1(d, False)),
          ("B_v2", lambda d: scan.pick_B_v2(d, False))],
    "C": [("C_v1", scan.pick_C_v1), ("C_v3", scan.pick_C_v3)],
    "D": [("D", scan.pick_D)],
    "E": [("E_v1", scan.pick_E_v1), ("E_v3", scan.pick_E_v3)],
    "F": [("F_v1", scan.pick_F_v1), ("F_v3", scan.pick_F_v3),
          ("F_v2", lambda d: scan.pick_F_v2(d))],
    "G": [("G", scan.pick_G)],
    "H": [("H", scan.pick_H)],
    "I": [("I", scan.pick_I)],
}

FWD = """
WITH b AS (
    SELECT code, date, open, high, low, close,
           lead(open)  OVER w AS n_open,
           lead(high)  OVER w AS n_high,
           lead(low)   OVER w AS n_low,
           lead(close) OVER w AS n_close,
           lead(close, 3) OVER w AS c3
    FROM bar_daily
    WHERE code IN (SELECT DISTINCT code FROM _c)
      AND date BETWEEN ?::DATE - INTERVAL 10 DAY AND ?::DATE + INTERVAL 10 DAY
    WINDOW w AS (PARTITION BY code ORDER BY date)
)
SELECT c.date, c.ver, c.code, c.name, c.c, b.n_open, b.n_high, b.n_low, b.n_close, b.c3
FROM _c c JOIN b ON c.code = b.code AND c.date = b.date
"""


def collect(con, start, end, modes, variants, top):
    dates = [r[0] for r in con.execute(
        "SELECT DISTINCT date FROM bar_daily WHERE date BETWEEN ? AND ? ORDER BY date",
        [start, end]).fetchall()]
    todo = []
    for m in modes:
        for label, fn in VARIANTS.get(m, []):
            if variants and label not in variants:
                continue
            todo.append((label, fn))
    print(f"{len(dates)} 个交易日 × {len(todo)} 个版本", flush=True)

    recs, t0 = [], time.time()
    for i, d in enumerate(dates, 1):
        ds = str(d)[:10]
        try:
            df = scan.cat_metrics(con, ds)
        except Exception as e:  # noqa: BLE001
            print(f"  {ds} 特征失败 {type(e).__name__}: {str(e)[:50]}", flush=True)
            continue
        if df.empty:
            continue
        for label, fn in todo:
            try:
                res = fn(df)
            except Exception as e:  # noqa: BLE001
                print(f"  {ds} {label} 失败 {type(e).__name__}: {str(e)[:40]}", flush=True)
                continue
            if res is None or res.empty:
                continue
            for _, r in res.head(top).iterrows():
                recs.append({"date": ds, "ver": label, "code": r["code"],
                             "name": r.get("name"), "c": float(r["c"])})
        if i % 40 == 0:
            print(f"  {i}/{len(dates)} 候选 {len(recs)} {time.time()-t0:.0f}s", flush=True)
        if i % 100 == 0 and recs:
            pd.DataFrame(recs).to_csv("outputs/bt_partial.csv", index=False, encoding="utf-8-sig")
    return pd.DataFrame(recs)


def evaluate(con, rec, start, end):
    con.register("_c", rec[["code", "date", "ver", "name", "c"]])
    try:
        df = con.execute(FWD, [start, end]).df()
    finally:
        con.unregister("_c")
    df = df.dropna(subset=["n_open", "n_close", "c"]).copy()
    df["gap"] = (df["n_open"] / df["c"] - 1) * 100
    lim = np.where(df["code"].str.startswith("bj"), 8.0,
                   np.where(df["code"].str[2:4].isin(["30", "68"]), 8.0, 4.0))
    ok = (df["gap"] <= lim) & (df["gap"] >= -8)
    yizi = (df["n_open"] >= df["n_high"] * 0.999) & (df["n_high"] <= df["n_low"] * 1.001)

    a = df[ok & ~yizi].copy()
    a["ret1"] = (a["n_close"] / a["n_open"] - 1) * 100
    a["ret3"] = (a["c3"] / a["n_open"] - 1) * 100

    b = df.copy()
    b["target"] = b["c"] * 1.02
    b = b[b["n_low"] <= b["target"]].copy()
    b["buy"] = np.minimum(b["n_open"], b["target"])
    b["ret1"] = (b["n_close"] / b["buy"] - 1) * 100
    b["ret3"] = (b["c3"] / b["buy"] - 1) * 100

    out = []
    for ver in sorted(df["ver"].unique()):
        ra, rb = a[a["ver"] == ver], b[b["ver"] == ver]
        days = max(ra["date"].nunique(), 1)
        out.append({
            "版本": ver,
            "A样本": len(ra),
            "A_T1": round(ra["ret1"].mean(), 2) if len(ra) else None,
            "A_胜率": round((ra["ret1"] > 0).mean() * 100, 1) if len(ra) else None,
            "A_T3": round(ra["ret3"].mean(), 2) if len(ra) else None,
            "B样本": len(rb),
            "B_T1": round(rb["ret1"].mean(), 2) if len(rb) else None,
            "B_胜率": round((rb["ret1"] > 0).mean() * 100, 1) if len(rb) else None,
            "每日均只": round(len(ra) / days, 2),
        })
    return pd.DataFrame(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", default="2025-01-01")
    ap.add_argument("--to", dest="end", default="2026-11-23")
    ap.add_argument("--modes", default="A,B,C,D,E,F,G")
    ap.add_argument("--variants", default="")
    ap.add_argument("--top", type=int, default=6)
    ap.add_argument("--save", default="")
    a = ap.parse_args()

    modes = [m.strip().upper() for m in a.modes.split(",") if m.strip()]
    variants = {v.strip() for v in a.variants.split(",") if v.strip()}
    con = store.connect(read_only=True)
    try:
        rec = collect(con, a.start, a.end, modes, variants, a.top)
        if rec.empty:
            print("无候选")
            return 1
        out = evaluate(con, rec, a.start, a.end)
    finally:
        con.close()
    print(f"\n== {a.start} ~ {a.end}（A=开盘买，B=回踩买）==")
    print(out.to_string(index=False))
    if a.save:
        out.to_csv(a.save, index=False, encoding="utf-8-sig")
        print("saved", a.save)
    return 0


if __name__ == "__main__":
    sys.exit(main())
