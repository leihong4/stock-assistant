# -*- coding: utf-8 -*-
"""箱体回踩买点：贴合「突破箱体 → 回踩 30 日线 → 缩量」这一手。

用户模板：奥雅股份(sz300949)、华盛昌(sz002980)、利通电子(sh603629)。
共同点不是形态长得一样，而是**买点条件一样**：
    ① 价格回到 30 日线附近（偏离 -2% ~ +5%）
    ② 当日缩量（量比 <= 0.9）
    ③ 没有跌破 30 日线（最低 >= ma30*0.97）
    ④ 距前 20 日最高回撤不大（>= -12%，箱体没走坏）
    ⑤ 25 日内出现过放量突击（>= 2 倍 25 日均量）—— 即「箱体已被突破过」

用法：
  python scripts/box_breakout.py --show sz300949 sz002980 sh603629
  python scripts/box_breakout.py --scan 2025-01-01
  python scripts/box_breakout.py --scan 2025-01-01 --vr 0.8 --dhi 0.03
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def feat_sql(since: str, spike: float) -> str:
    return f"""
WITH f AS (
  SELECT code, date, open, high, low, close, volume, amount, pct,
         avg(close)  OVER w30 AS ma30,
         avg(volume) OVER w5  AS v5,
         avg(volume) OVER w25 AS v25,
         max(high)   OVER (PARTITION BY code ORDER BY date ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING) AS hi20,
         max(pct)    OVER (PARTITION BY code ORDER BY date ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING) AS maxpct20,
         lead(close) OVER w AS c1,
         lead(close, 3) OVER w AS c3,
         lead(close, 5) OVER w AS c5,
         lead(low) OVER w AS l1,
         lag(close, 60) OVER w AS c60
  FROM bar_daily
  WHERE date >= DATE '{since}' - INTERVAL 60 DAY
  WINDOW w   AS (PARTITION BY code ORDER BY date),
         w5  AS (PARTITION BY code ORDER BY date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW),
         w25 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 24 PRECEDING AND CURRENT ROW),
         w30 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 29 PRECEDING AND CURRENT ROW)
),
g AS (
  SELECT f.*,
         lag(ma30, 5) OVER (PARTITION BY code ORDER BY date) AS ma30_5,
         CASE WHEN v25 > 0 AND volume >= {spike} * v25 THEN 1 ELSE 0 END AS spike_day
  FROM f
),
h AS (
  SELECT g.*,
         max(spike_day) OVER (PARTITION BY code ORDER BY date ROWS BETWEEN 25 PRECEDING AND 1 PRECEDING) AS had_spike
  FROM g
)
SELECT code, date, close, round(ma30, 2) ma30, round(close/ma30 - 1, 3) dist,
       round(volume/NULLIF(v5, 0), 2) vr,
       round(close/NULLIF(hi20, 0) - 1, 3) dd20,
       round(maxpct20, 1) maxpct20,
       had_spike, c1, c3, c5, l1
FROM h
"""


def show(con, code: str, n: int = 10):
    sql = feat_sql("2026-01-01", 2.0) + f" WHERE code = '{code}' AND ma30 IS NOT NULL ORDER BY date DESC LIMIT {n}"
    df = con.execute(sql).df().iloc[::-1]
    print(f"\n=== {code}")
    print(" 日期        收盘   MA30   偏离   量比  距20日高 突击")
    for _, r in df.iterrows():
        print(f" {str(r['date'])[:10]} {r['close']:7.2f} {r['ma30']:7.2f} {r['dist']*100:+6.1f}% "
              f"{r['vr']:5.2f} {r['dd20']*100:+6.1f}% {'✓' if r['had_spike'] else '·'}")


def scan(con, since: str, vr_max: float, dlo: float, dhi: float, dd: float, spike: float):
    sql = feat_sql(since, spike) + f"""
    WHERE date >= DATE '{since}'
      AND ma30 IS NOT NULL AND v5 > 0 AND hi20 IS NOT NULL AND c5 IS NOT NULL
      AND close/ma30 - 1 BETWEEN {dlo} AND {dhi}
      AND volume/NULLIF(v5, 0) <= {vr_max}
      AND low >= ma30 * 0.97
      AND close/hi20 - 1 >= {dd}
      AND had_spike = 1
    """
    df = con.execute(sql).df()
    if df.empty:
        print("无样本")
        return
    df["r1"] = df["c1"] / df["close"] - 1
    df["r3"] = df["c3"] / df["close"] - 1
    df["r5"] = df["c5"] / df["close"] - 1
    df["dd1"] = df["l1"] / df["close"] - 1
    print(f"样本 {len(df)} 条（{since} 起；vr<={vr_max} 偏离[{dlo},{dhi}] 回撤>={dd} 突击>{spike}x）")
    for k in ("r1", "r3", "r5"):
        col = df[k].dropna()
        if len(col):
            print(f"  {k}: 均值 {col.mean()*100:+.2f}%  中位 {col.median()*100:+.2f}%  胜率 {(col > 0).mean()*100:.1f}%")
    print(f"  次日最低 均值 {df['dd1'].mean()*100:+.2f}%  跌破-4% {(df['dd1'] <= -0.04).mean()*100:.1f}%")
    out = os.path.join(BASE, "outputs", "box_breakout_samples.csv")
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print(f"  明细 {out}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", nargs="*")
    ap.add_argument("--scan", default="")
    ap.add_argument("--vr", type=float, default=0.9)
    ap.add_argument("--dlo", type=float, default=-0.02)
    ap.add_argument("--dhi", type=float, default=0.05)
    ap.add_argument("--dd", type=float, default=-0.12)
    ap.add_argument("--spike", type=float, default=2.0)
    a = ap.parse_args()
    con = store.connect(read_only=True)
    try:
        for c in a.show or []:
            show(con, c)
        if a.scan:
            scan(con, a.scan, a.vr, a.dlo, a.dhi, a.dd, a.spike)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
