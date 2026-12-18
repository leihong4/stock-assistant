# -*- coding: utf-8 -*-
"""板块强度：先看钱往哪去，再看谁在车上

背景（2026-11-23 用户批评）：系统是「个股中心」，看不到"元件/PCB 齐拉 → 回封 →
机器人/传媒扩散"这种轮动。这个模块补的就是板块层。

行业字段优先 `stk_meta.ind_sw`（申万一级，覆盖全 A、不受东财限流影响），
回退 `stk_meta.industry`（新浪 49 粗分类，科创板/北交所缺失）。

指标：zt 涨停数、med_pct 中位涨幅、up_ratio 上涨占比、amt_ratio 放量倍数、lead 最强股
强度分 = zt*3 + med_pct*2 + (amt_ratio-1).clip(-1,3)*10 + up_ratio/10

用法：python sector.py [--date 2026-11-23] [--top 8]
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

IND = "coalesce(m.ind_sw, m.industry)"

BASE_SQL = f"""
WITH d AS (
    SELECT b.code, b.date, b.pct, b.amount, {IND} AS ind,
           coalesce(z.is_zt, FALSE) AS is_zt
    FROM bar_daily b
    JOIN stk_meta m ON b.code = m.code
    LEFT JOIN zt_derived z ON b.code = z.code AND b.date = z.date
    WHERE {IND} IS NOT NULL AND b.date <= ?
)
SELECT c.ind AS industry,
       count(*) AS n,
       count(*) FILTER (WHERE c.is_zt) AS zt,
       round(median(c.pct), 2) AS med_pct,
       round(count(*) FILTER (WHERE c.pct > 0) * 100.0 / count(*), 0) AS up_ratio,
       sum(c.amount) AS amt,
       arg_max(c.code, c.pct) AS lead_code,
       round(max(c.pct), 2) AS lead_pct
FROM d c
WHERE c.date = ?
GROUP BY 1
HAVING count(*) >= 5
"""

AMT20_SQL = f"""
WITH d AS (
    SELECT b.date, b.amount, {IND} AS ind
    FROM bar_daily b JOIN stk_meta m ON b.code = m.code
    WHERE {IND} IS NOT NULL AND b.date <= ?
)
SELECT ind, avg(amt) AS a20 FROM (
    SELECT ind, date, sum(amount) AS amt FROM d WHERE date < ? GROUP BY 1, 2
) GROUP BY 1
"""


def sector_strength(con, date: str):
    df = con.execute(BASE_SQL, [date, date]).df()
    if df.empty:
        return df
    a20 = con.execute(AMT20_SQL, [date, date]).df()
    df = df.merge(a20, left_on="industry", right_on="ind", how="left")
    df["amt_ratio"] = (df["amt"] / df["a20"]).round(2).fillna(1.0)
    df["score"] = (df["zt"] * 3 + df["med_pct"] * 2
                   + (df["amt_ratio"] - 1).clip(-1, 3) * 10 + df["up_ratio"] / 10)
    df = df.sort_values("score", ascending=False).reset_index(drop=True)
    df["rank"] = df.index + 1
    return df




LIVE_SQL = """
WITH l AS (
    SELECT q.code, q.pct, q.amount,
           coalesce(m.ind_sw, m.industry) AS ind,
           CASE WHEN substr(q.code,1,2) = 'bj' THEN 30
                WHEN substr(q.code,3,2) IN ('30','68') THEN 20 ELSE 10 END AS lim
    FROM live_quote q
    JOIN stk_meta m ON q.code = m.code
    WHERE coalesce(m.ind_sw, m.industry) IS NOT NULL AND q.date = ?
)
SELECT ind AS industry, count(*) AS n,
       count(*) FILTER (WHERE pct >= lim - 0.3) AS zt,
       round(median(pct), 2) AS med_pct,
       round(count(*) FILTER (WHERE pct > 0) * 100.0 / count(*), 0) AS up_ratio,
       sum(amount) AS amt
FROM l GROUP BY 1 HAVING count(*) >= 5
"""


def sector_strength_live(con):
    """用盘中实时报价算板块强度；返回 (df, 更新时间)。无实时数据时返回 (空, None)"""
    try:
        row = con.execute("SELECT max(date), max(updated_at) FROM live_quote").fetchone()
    except Exception:  # noqa: BLE001
        return pd.DataFrame(), None
    if not row or row[0] is None:
        return pd.DataFrame(), None
    d, ts = str(row[0])[:10], row[1]
    # 过期保护：超过 45 分钟没刷新就当作停更（引擎收盘后已退出）
    try:
        from datetime import datetime as _dt
        if ts is not None and (_dt.now() - ts).total_seconds() > 2700:
            return pd.DataFrame(), None
    except Exception:  # noqa: BLE001
        pass
    df = con.execute(LIVE_SQL, [d]).df()
    if df.empty:
        return df, None
    a20 = con.execute(AMT20_SQL, [d, d]).df()
    df = df.merge(a20, left_on="industry", right_on="ind", how="left")
    df["amt_ratio"] = (df["amt"] / df["a20"]).round(2).fillna(1.0)
    df["score"] = (df["zt"] * 3 + df["med_pct"] * 2
                   + (df["amt_ratio"] - 1).clip(-1, 3) * 10 + df["up_ratio"] / 10)
    df = df.sort_values("score", ascending=False).reset_index(drop=True)
    df["rank"] = df.index + 1
    return df, str(ts)[11:16] if ts is not None else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--top", type=int, default=10)
    a = ap.parse_args()
    con = store.connect()
    try:
        date = a.date or str(con.execute("SELECT max(date) FROM bar_daily").fetchone()[0])[:10]
        df = sector_strength(con, date)
    finally:
        con.close()
    if df.empty:
        print("行业归属数据不足（先跑 fetch_industry_sw.py）")
        return 1
    cols = ["rank", "industry", "n", "zt", "med_pct", "up_ratio", "amt_ratio",
            "lead_code", "lead_pct", "score"]
    print(f"{date} 板块强度 Top{a.top}（共 {len(df)} 个行业）")
    print(df.head(a.top)[cols].round(2).to_string(index=False))
    print("\n今日走弱（个股需降权）：")
    print(df.tail(3)[["rank", "industry", "zt", "med_pct", "up_ratio", "score"]]
          .round(2).to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
