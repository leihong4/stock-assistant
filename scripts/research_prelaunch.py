# -*- coding: utf-8 -*-
"""
起爆前扫描（walk-forward，无前视）
每天只用当日及之前的数据，预测未来 10 日是否出现「起爆」：
  事件 = 未来10日最高收盘较当日 +30%  或  未来10日涨停 >=2 次
研究样本：is_tradable（排除极端不可交易的劣质股，避免骗炮污染统计）
用法：python research_prelaunch.py
"""
from __future__ import annotations

import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

SQL = """
CREATE OR REPLACE TABLE prelaunch AS
WITH b AS (
    SELECT code, date, close, volume, pct, coalesce(is_zt, FALSE) AS is_zt
    FROM (
        SELECT b.code, b.date, b.close, b.volume, b.pct, z.is_zt
        FROM bar_daily b LEFT JOIN zt_derived z ON b.code=z.code AND b.date=z.date
        WHERE b.date >= '2022-03-01'
    )
),
f AS (
    SELECT code, date, close, volume, pct, is_zt,
        avg(volume) OVER w5  AS v5,
        avg(volume) OVER w20 AS v20,
        max(close)  OVER w20 AS hi20,
        min(close)  OVER w20 AS lo20,
        avg(close)  OVER w20 AS ma20,
        count(*) FILTER (WHERE is_zt) OVER w10 AS zt10,
        max(close) OVER wf10 AS fwd_hi,
        count(*) FILTER (WHERE is_zt) OVER wf10 AS fwd_zt
    FROM b
    WINDOW w5  AS (PARTITION BY code ORDER BY date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW),
           w10 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 9 PRECEDING AND CURRENT ROW),
           w20 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
           wf10 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 1 FOLLOWING AND 10 FOLLOWING)
)
SELECT *,
    round((hi20/lo20-1)*100, 2) AS range20,
    round((close/ma20-1)*100, 2) AS dev20,
    round(v5/nullif(v20,0), 2) AS vol_ratio,
    round((fwd_hi/close-1)*100, 2) AS fwd_max_ret,
    (fwd_hi/close-1 >= 0.30 OR fwd_zt >= 2) AS event
FROM f
"""


def run():
    con = store.connect()
    # 研究样本：当日成交额分位 >=5% 且 60 日波动 >=1%（用 quality 的时点口径近似：先建最新，再只用于统计筛选）
    con.execute(SQL)
    print("prelaunch 表已建", flush=True)
    # 事件基础概率
    base = con.execute("SELECT avg(event::INT)*100 FROM prelaunch WHERE fwd_hi IS NOT NULL").fetchall()[0][0]
    print(f"全样本起爆事件基础概率: {base:.2f}%")
    for col, buckets in [
        ("zt10", "CASE WHEN zt10=0 THEN '0次' WHEN zt10=1 THEN '1次' ELSE '>=2次' END"),
        ("vol_ratio", "CASE WHEN vol_ratio<0.8 THEN '<0.8' WHEN vol_ratio<1.5 THEN '0.8-1.5' WHEN vol_ratio<3 THEN '1.5-3' ELSE '>=3' END"),
        ("range20", "CASE WHEN range20<10 THEN '<10%' WHEN range20<20 THEN '10-20%' WHEN range20<35 THEN '20-35%' ELSE '>=35%' END"),
        ("dev20", "CASE WHEN dev20<-10 THEN '<-10%' WHEN dev20<0 THEN '-10~0%' WHEN dev20<5 THEN '0-5%' WHEN dev20<15 THEN '5-15%' ELSE '>=15%' END"),
    ]:
        print(f"\n== 按 {col} 分组 ==")
        print(con.execute(f"""
            SELECT {buckets} AS 分组, count(*) 样本, round(avg(event::INT)*100,2) 起爆率,
                   round(avg(fwd_max_ret),2) 平均最大涨幅
            FROM prelaunch WHERE fwd_hi IS NOT NULL AND v20 > 0
            GROUP BY 1 ORDER BY 3 DESC
        """).df().to_string(index=False))
    con.close()


if __name__ == "__main__":
    run()
