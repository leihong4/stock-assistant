# -*- coding: utf-8 -*-
"""
垃圾股过滤 v2：相对口径 + 时点正确（point-in-time）
- 不用固定金额（对不同体量不公平）
- 用：同日成交额分位、板块内相对成交额、相对强度、10日涨停密度
用法：
    python quality.py --build              # 最新快照（今天筛股用）
    python quality.py --at 2025-07-01      # 指定日期的时点口径（回测用，无前视）
    python quality.py --demo               # 对比国际复材/长海股份
"""
from __future__ import annotations

import argparse
import sys
import os

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

# 时点口径 SQL：所有窗口都截止到 ? 日，不引入未来数据
QUALITY_AT = """
WITH b AS (
    SELECT b.code, b.date, b.close, b.volume, b.pct, coalesce(z.is_zt, FALSE) AS is_zt,
           row_number() OVER (PARTITION BY b.code ORDER BY b.date DESC) AS rn
    FROM bar_daily b
    LEFT JOIN zt_derived z ON b.code = z.code AND b.date = z.date
    WHERE b.date <= ?
),
w AS (
    SELECT code,
           avg(close * volume * 100) FILTER (WHERE rn <= 20) / 1e8 AS amt20,
           stddev_samp(pct) FILTER (WHERE rn <= 60) AS vol_std,
           count(*) FILTER (WHERE rn <= 10 AND is_zt) AS zt10,
           count(*) FILTER (WHERE rn <= 250 AND is_zt) AS zt250,
           max(close) FILTER (WHERE rn = 1) AS c0,
           max(close) FILTER (WHERE rn = 60) AS c60,
           max(close) FILTER (WHERE rn = 250) AS c250
    FROM b GROUP BY code
),
ind AS (
    SELECT m.industry,
           median(w.c0 / w.c60 - 1) * 100 AS ind_ret60,
           median(w.amt20) AS ind_amt
    FROM w JOIN stk_meta m ON w.code = m.code
    WHERE m.industry IS NOT NULL AND w.c60 IS NOT NULL
    GROUP BY 1
),
x AS (
    SELECT w.code, m.industry, m.name,
           round(w.amt20, 3) AS amt20_yi,
           w.zt10, w.zt250,
           round((w.c0 / w.c250 - 1) * 100, 1) AS ret250,
           round((w.c0 / w.c60 - 1) * 100, 1) AS ret60,
           round((w.c0 / w.c60 - 1) * 100 - ind.ind_ret60, 1) AS rs60,
           round(w.amt20 / nullif(ind.ind_amt, 0), 2) AS amt_vs_ind,
           round(w.vol_std, 2) AS vol_std
    FROM w LEFT JOIN stk_meta m ON w.code = m.code LEFT JOIN ind ON m.industry = ind.industry
),
p AS (
    SELECT *, percent_rank() OVER (ORDER BY amt20_yi) AS amt_pct FROM x
)
SELECT *,
       -- 长期没戏：只用于「观察名单之外」的参考，默认不用于冷启动扫描
       CASE WHEN coalesce(zt250,0) = 0 AND ret250 < 20 AND amt_pct < 0.35 THEN 1 ELSE 0 END AS flag_dead,
       -- 无建仓痕迹：极低成交额 + 极低波动
       CASE WHEN amt_pct < 0.08 AND vol_std < 1.5 THEN 1 ELSE 0 END AS flag_dull,
       -- 板块内远落后（只在同板块选票时用）
       CASE WHEN rs60 < -20 THEN 1 ELSE 0 END AS flag_laggard,
       -- 流动性过低（相对口径，非固定金额）
       CASE WHEN amt_pct < 0.08 THEN 1 ELSE 0 END AS flag_illiquid,
       -- 模式 A：能不能交易（冷启动扫描用，只排除极端不可交易）
       CASE WHEN amt_pct < 0.05 OR vol_std < 1.0 THEN 0 ELSE 1 END AS is_tradable,
       -- 模式 B：板块内选强（有热点时用）
       CASE WHEN coalesce(amt_vs_ind, 1) < 0.30 OR coalesce(rs60, 0) < -15 THEN 0 ELSE 1 END AS is_leader_zone,
       -- 默认：只按可交易性，不做业绩过滤（避免筛掉冷启动龙头）
       CASE WHEN amt_pct < 0.05 OR vol_std < 1.0 THEN 0 ELSE 1 END AS is_clean
FROM p
"""


def quality_at(con, date: str) -> pd.DataFrame:
    return con.execute(QUALITY_AT, [date]).df()


def build(con):
    latest = con.execute("SELECT max(date) FROM bar_daily").fetchall()[0][0]
    df = quality_at(con, str(latest))
    con.execute("DROP TABLE IF EXISTS stock_quality")
    con.register("_q", df)
    con.execute("CREATE TABLE stock_quality AS SELECT * FROM _q")
    con.unregister("_q")
    n, c = len(df), int(df["is_clean"].sum())
    print(f"stock_quality（时点 {latest}）: {n:,} 只，clean {c:,} 只（{c/n*100:.0f}%）")
    print(df[df["is_clean"] == 0].groupby("flag_dead").size().to_string())
    return df


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--at", default="")
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()
    con = store.connect()
    store.init_schema(con)
    if a.build:
        build(con)
    if a.at:
        df = quality_at(con, a.at)
        print(f"{a.at}: {len(df)} 只，clean {int(df.is_clean.sum())}")
        print(df[df.code.isin(["sz301526", "sz300196"])].to_string(index=False))
    if a.demo:
        for d in ["2025-07-01", "2026-01-15"]:
            df = quality_at(con, d)
            print(f"\n== {d} ==")
            print(df[df.code.isin(["sz301526", "sz300196"])].to_string(index=False))
    con.close()
