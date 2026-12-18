# -*- coding: utf-8 -*-
"""
特征层：把原始表加工成「模型直接吃」的截面宽表。
    python features.py --build all
表：
    f_stock_day  个股日频截面（涨跌幅/多周期涨幅/回撤/量能/涨停状态/连板/封单比/行业）
    f_board_day  行业（涨停池口径）日频：涨停数/连板高度/平均封单比
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

SQL_STOCK = """
CREATE OR REPLACE TABLE f_stock_day AS
WITH b AS (
    SELECT code, date, open, high, low, close, volume, pct,
           lag(close, 5)  OVER (PARTITION BY code ORDER BY date) AS c5,
           lag(close, 10) OVER (PARTITION BY code ORDER BY date) AS c10,
           lag(close, 20) OVER (PARTITION BY code ORDER BY date) AS c20,
           lag(close, 60) OVER (PARTITION BY code ORDER BY date) AS c60,
           max(close) OVER (PARTITION BY code ORDER BY date
                            ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS hi20,
           min(close) OVER (PARTITION BY code ORDER BY date
                            ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS lo20,
           avg(volume) OVER (PARTITION BY code ORDER BY date
                             ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS v5,
           avg(volume) OVER (PARTITION BY code ORDER BY date
                             ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS v20
    FROM bar_daily
)
SELECT
    b.code, b.date, b.close, b.pct, b.volume,
    round((b.close / b.c5  - 1) * 100, 2) AS pct_5d,
    round((b.close / b.c10 - 1) * 100, 2) AS pct_10d,
    round((b.close / b.c20 - 1) * 100, 2) AS pct_20d,
    round((b.close / b.c60 - 1) * 100, 2) AS pct_60d,
    round((b.close / b.hi20 - 1) * 100, 2) AS dd20,
    round(b.close / nullif(b.hi20, 0) * 100, 2) AS pos_in_20d,
    round(b.volume / nullif(b.v5, 0), 2)  AS vol_ratio5,
    round(b.v5 / nullif(b.v20, 0), 2)     AS vol_shrink,
    round((b.close - b.low) / nullif(b.high - b.low, 0) * 100, 1) AS close_pos,
    CASE WHEN z.code IS NOT NULL THEN 1 ELSE 0 END AS is_zt,
    CASE WHEN d.code IS NOT NULL THEN 1 ELSE 0 END AS is_dt,
    CASE WHEN zb.code IS NOT NULL THEN 1 ELSE 0 END AS is_zb,
    z.lbc, z.fbt, round(z.fund / nullif(z.float_mv,0) * 100, 2) AS fund_ratio,
    z.industry AS zt_industry, z.name,
    round(m.float_mv, 0) AS float_mv_yi, m.board
FROM b
LEFT JOIN zt_pool z ON b.code = z.code AND b.date = z.date
LEFT JOIN dt_pool d ON b.code = d.code AND b.date = d.date
LEFT JOIN zb_pool zb ON b.code = zb.code AND b.date = zb.date
LEFT JOIN stk_meta m ON b.code = m.code
"""

SQL_BOARD = """
CREATE OR REPLACE TABLE f_board_day AS
SELECT date, industry AS board,
       count(*) AS zt_n,
       max(lbc) AS max_lbc,
       round(avg(fund / nullif(float_mv,0) * 100), 2) AS avg_fund_ratio,
       round(sum(amount) / 1e8, 2) AS zt_amount_yi,
       round(avg(pct), 2) AS avg_pct
FROM zt_pool
WHERE industry IS NOT NULL AND industry <> ''
GROUP BY 1, 2
"""

SQL_VIEWS = """
CREATE OR REPLACE VIEW v_zt_today AS
SELECT f.date, f.code, f.name, f.lbc, f.fbt, f.fund_ratio, f.pct_5d, f.pct_20d,
       f.float_mv_yi, f.zt_industry, f.vol_ratio5,
       b.zt_n AS board_zt_n, b.max_lbc AS board_max_lbc
FROM f_stock_day f
LEFT JOIN f_board_day b ON f.date = b.date AND f.zt_industry = b.board
WHERE f.is_zt = 1
"""


def build(con, what: str = "all"):
    t0 = time.time()
    if what in ("all", "stock"):
        con.execute(SQL_STOCK)
        n = con.execute("SELECT count(*) FROM f_stock_day").fetchone()[0]
        print(f"f_stock_day: {n:,} 行  {time.time()-t0:.1f}s", flush=True)
    if what in ("all", "board"):
        con.execute(SQL_BOARD)
        n = con.execute("SELECT count(*) FROM f_board_day").fetchone()[0]
        print(f"f_board_day: {n:,} 行", flush=True)
    if what in ("all", "views"):
        for stmt in SQL_VIEWS.split(";"):
            if stmt.strip():
                con.execute(stmt)
        print("视图已建: v_zt_today", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", default="all")
    a = ap.parse_args()
    con = store.connect()
    store.init_schema(con)
    build(con, a.build)
    con.close()
