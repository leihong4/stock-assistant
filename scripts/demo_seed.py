# -*- coding: utf-8 -*-
"""生成一个**合成**演示库，让公开版不依赖真实行情也能把页面点亮。

    python scripts/demo_seed.py                 # 生成 db/demo.duckdb
    $env:SA_DB_PATH="db/demo.duckdb"; python app/server.py --port 8800

说明：
- 全部数据是随机的（价格、涨停、成交量），**不代表任何真实标的**；
- 只写 demo.duckdb，不碰真实库；
- 固定随机种子（--seed 42），可复现。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import settings  # noqa: E402

BASE = settings.BASE
N_DAYS = 130
END = date(2026, 12, 17)


def weekdays(end: date, n: int) -> list[date]:
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()
    random.seed(a.seed)

    import duckdb
    import pandas as pd

    import store

    out = os.path.join(BASE, "db", "demo.duckdb")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if os.path.exists(out):
        os.remove(out)                      # 只删自己的 demo 文件
    store.DB_PATH = out
    con = store.connect()
    store.init_schema(con)
    try:
        con.execute("ALTER TABLE stk_meta ADD COLUMN IF NOT EXISTS ind_sw VARCHAR")
    except Exception:  # noqa: BLE001
        pass

    dates = weekdays(END, N_DAYS)
    stocks = []
    for i in range(1, 21):
        stocks.append((f"sz00{i:04d}", f"示例主板{i:02d}", 0.10))
    for i in range(1, 21):
        stocks.append((f"sz30{i:04d}", f"示例创业{i:02d}", 0.20))
    for i in range(1, 21):
        stocks.append((f"sh68{i:04d}", f"示例科创{i:02d}", 0.20))

    bars, zts, metas = [], [], []
    for code, name, lim in stocks:
        regime = random.choice(["up", "up", "flat", "down"])
        drift = {"up": 0.010, "flat": 0.001, "down": -0.006}[regime]
        px = random.uniform(8, 60)
        shares = random.uniform(2e8, 1e9)
        lbc = 0
        for d in dates:
            r = drift + random.gauss(0, 0.022)
            if random.random() < 0.06:
                r = lim
            elif random.random() < 0.03:
                r = -lim * 0.8
            r = max(-lim, min(lim, r))
            prev = px
            px = round(prev * (1 + r), 2)
            op = round(prev * (1 + random.gauss(0, 0.008)), 2)
            hi = round(max(op, px) * (1 + random.random() * 0.015), 2)
            lo = round(min(op, px) * (1 - random.random() * 0.015), 2)
            vol = round(random.uniform(2e4, 2e5) * (2.5 if abs(r) > 0.05 else 1.0))
            bars.append({"code": code, "date": d, "open": op, "high": hi, "low": lo, "close": px,
                         "volume": vol, "amount": px * vol * 100, "pct": round((px / prev - 1) * 100, 2),
                         "turnover": vol * 100 / shares, "float_mv": px * shares / 1e8,
                         "adj_factor": 1.0, "source": "demo"})
            is_zt = r >= lim * 0.999
            lbc = lbc + 1 if is_zt else 0
            if is_zt:
                zts.append({"date": d, "code": code, "name": name, "close": px, "prev_close": prev,
                            "pct": round((px / prev - 1) * 100, 2), "rule": lim,
                            "limit_price": round(prev * (1 + lim), 2), "is_zt": True, "is_dt": False,
                            "is_yizi": False, "is_zb": False, "lbc": lbc, "source": "demo"})
        metas.append({"code": code, "name": name, "board": code[:4], "industry": "示例行业",
                      "ind_sw": "示例行业", "float_mv": px * shares / 1e8, "total_mv": px * shares / 1e8})

    bdf = pd.DataFrame(bars)
    con.execute("DELETE FROM bar_daily")
    store.upsert(con, "bar_daily", bdf, ["code", "date"])
    if zts:
        zdf = pd.DataFrame(zts)
        con.execute("DROP TABLE IF EXISTS zt_derived")
        con.register("_v", zdf)
        con.execute("CREATE TABLE zt_derived AS SELECT * FROM _v")   # 与 derive_zt.py 同款建表
        con.unregister("_v")
    else:
        zdf = pd.DataFrame(columns=["date", "code", "is_zt", "lbc"])

    mdf = bdf.groupby("date").agg(up_n=("pct", lambda s: int((s > 0).sum())),
                                  down_n=("pct", lambda s: int((s < 0).sum())),
                                  flat_n=("pct", lambda s: int((s == 0).sum())),
                                  median_pct=("pct", "median"),
                                  amount=("amount", "sum")).reset_index()
    zc = zdf.groupby("date").size().rename("zt_n").reset_index() if len(zdf) else pd.DataFrame({"date": [], "zt_n": []})
    mdf = mdf.merge(zc, on="date", how="left").fillna({"zt_n": 0})
    mdf["zt_n"] = mdf["zt_n"].astype(int)
    mdf["dt_n"] = 0
    mdf["zb_n"] = 0
    mdf["max_lbc"] = 3
    store.upsert(con, "market_daily", mdf, ["date"])

    store.upsert(con, "stk_meta", pd.DataFrame(metas), ["code"])

    # 演示用信号（不是真实候选）
    last = dates[-1]
    rows = []
    for i, (code, name, lim) in enumerate(stocks[-8:]):
        rows.append({"id": f"demo_{last:%Y%m%d}_{code}_A", "signal_date": last, "code": code, "name": name,
                     "strategy": "A_scan", "score": round(random.uniform(0.5, 0.9), 2),
                     "entry_cond": json.dumps({"gap_max": 0.04, "gap_min": -0.08, "note": "示例条件"}, ensure_ascii=False),
                     "reason": "示例数据：仅用于演示页面", "status": "pending",
                     "created_at": "2026-12-17 15:40:00"})
    con.execute("DELETE FROM signals WHERE id LIKE 'demo_%'")
    store.upsert(con, "signals", pd.DataFrame(rows), ["id"])

    n = con.execute("SELECT count(*) FROM bar_daily").fetchone()[0]
    con.close()
    print(f"已生成合成演示库：{out}")
    print(f"  {len(stocks)} 只 × {len(dates)} 天 = {n} 行；涨停 {len(zts)} 条；信号 {len(rows)} 条")
    print('启动：$env:SA_DB_PATH="db/demo.duckdb"; python app/server.py --port 8800')
    return 0


if __name__ == "__main__":
    sys.exit(main())
