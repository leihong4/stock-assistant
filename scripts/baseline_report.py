# -*- coding: utf-8 -*-
"""基线对照：涨停股 / 二波起爆 / 我们的信号池，次日表现对比。

回答一个问题：**我们的候选池，比"闭眼买涨停"强吗？**
顺带检验两条交易原则：做强不做弱（首板 vs 连板）、做龙头不做跟风（成交额分层）。

口径：
  入场   = 当日收盘价买入（信号池即当日收盘可得）
  出场   = 次日收盘（T+1）；同时给出次日开盘买入的对照
  止损   = 次日最低相对开盘 <= -4%
  止盈   = 次日最高相对开盘 >= +4%
  复权   = 不复权（bar_daily 原值）；除权日有噪声，占比很小

二波起爆（简化版，参数透明）：
  ① 前 20 日涨幅 >= 15%（有过一波）
  ② 前 10 日振幅 <= 12%（横盘）
  ③ 当日收盘 > 前 10 日最高（突破箱体）
  ④ 当日涨幅 >= 5% 且 当日未涨停（否则归入涨停组）

用法：python scripts/baseline_report.py [--from 2025-01-01] [--to 2026-12-04]
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MET = """
  count(*) AS n,
  round(avg(no/close - 1) * 100, 2)  AS gap,
  round(avg(nc/close - 1) * 100, 2)  AS t1,
  round(avg(nc/no - 1) * 100, 2)     AS t1_open,
  round(avg(nh/no - 1) * 100, 2)     AS hi_open,
  round(avg(nl/no - 1) * 100, 2)     AS lo_open,
  round(100.0 * sum(CASE WHEN nc/close - 1 > 0 THEN 1 ELSE 0 END) / count(*), 1) AS win,
  round(100.0 * sum(CASE WHEN nl/no - 1 <= -0.04 THEN 1 ELSE 0 END) / count(*), 1) AS p_stop,
  round(100.0 * sum(CASE WHEN nh/no - 1 >= 0.04 THEN 1 ELSE 0 END) / count(*), 1) AS p_tp
"""


def cte(frm: str) -> str:
    return f"""
WITH b AS (
  SELECT d.code, d.date, d.open, d.high, d.low, d.close, d.pct, d.amount,
         lag(d.close) OVER w AS pc,
         lag(d.close, 20) OVER w AS pc20,
         lead(d.open)  OVER w AS no,
         lead(d.high)  OVER w AS nh,
         lead(d.low)   OVER w AS nl,
         lead(d.close) OVER w AS nc,
         max(d.high) OVER (PARTITION BY d.code ORDER BY d.date ROWS BETWEEN 10 PRECEDING AND 1 PRECEDING) AS hi10,
         min(d.low)  OVER (PARTITION BY d.code ORDER BY d.date ROWS BETWEEN 10 PRECEDING AND 1 PRECEDING) AS lo10
  FROM bar_daily d
  WHERE d.date >= DATE '{frm}' - INTERVAL 40 DAY
  WINDOW w AS (PARTITION BY d.code ORDER BY d.date)
),
zt AS (
  SELECT b.*, t.lbc,
         ntile(5) OVER (PARTITION BY b.date ORDER BY b.amount) AS ar
  FROM b JOIN zt_derived t ON t.code = b.code AND t.date = b.date
  WHERE t.is_zt AND b.no IS NOT NULL AND b.nc IS NOT NULL
),
clean AS (
  SELECT b.*, COALESCE(t.is_zt, FALSE) AS is_zt
  FROM b LEFT JOIN zt_derived t ON t.code = b.code AND t.date = b.date
  WHERE b.no IS NOT NULL AND b.pc IS NOT NULL AND b.nc IS NOT NULL
)
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="frm", default="2025-01-01")
    ap.add_argument("--to", dest="to", default="2026-12-04")
    a = ap.parse_args()
    C = cte(a.frm)

    con = store.connect(read_only=True)
    try:
        sql_a = C + f"""
        SELECT grp, {MET}
        FROM (
          SELECT CASE WHEN lbc <= 1 THEN 'A1 涨停·首板' ELSE 'A2 涨停·连板(≥2)' END AS grp, * FROM zt
          UNION ALL
          SELECT CASE WHEN ar = 5 THEN 'A3 涨停·龙头(额前20%)'
                      WHEN ar = 1 THEN 'A4 涨停·跟风(额后20%)' END AS grp, * FROM zt
        ) v
        WHERE v.date BETWEEN DATE '{a.frm}' AND DATE '{a.to}' AND grp IS NOT NULL
        GROUP BY grp ORDER BY grp
        """
        df_a = con.execute(sql_a).df()

        sql_b = C + f"""
        SELECT 'B 二波起爆' AS grp, {MET}
        FROM clean
        WHERE date BETWEEN DATE '{a.frm}' AND DATE '{a.to}'
          AND NOT is_zt AND pc20 IS NOT NULL AND hi10 IS NOT NULL AND lo10 > 0
          AND (close/pc20 - 1) >= 0.15
          AND (hi10 - lo10)/lo10 <= 0.12
          AND close > hi10 AND pct >= 5
        """
        df_b = con.execute(sql_b).df()

        sql_c = C + f"""
        SELECT 'C 信号池(scan)' AS grp, {MET}
        FROM clean c JOIN signals s ON s.code = c.code AND s.signal_date = c.date
        WHERE c.date BETWEEN DATE '{a.frm}' AND DATE '{a.to}'
        """
        df_c = con.execute(sql_c).df()
    finally:
        con.close()

    import pandas as pd
    df = pd.concat([df_a, df_b, df_c], ignore_index=True)[
        ["grp", "n", "gap", "t1", "t1_open", "hi_open", "lo_open", "win", "p_stop", "p_tp"]]

    out = os.path.join(BASE, "outputs", f"基线对照_{datetime.now():%Y%m%d}.md")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(f"# 基线对照（{a.frm} ~ {a.to}）\n\n")
        f.write("入场=当日收盘；T+1=次日收盘；T+1(开)=次日开盘买入。单位：%。\n\n")
        f.write("| 组 | 样本 | 次日跳空 | T+1 | T+1(开) | 次日最高(自开) | 次日最低(自开) | 胜率 | 触-4% | 触+4% |\n")
        f.write("|---|---|---|---|---|---|---|---|---|---|\n")
        for _, r in df.iterrows():
            f.write(f"| {r.grp} | {int(r.n)} | {r.gap} | {r.t1} | {r.t1_open} | "
                    f"{r.hi_open} | {r.lo_open} | {r.win} | {r.p_stop} | {r.p_tp} |\n")
        f.write("""
## 读这张表之前必须知道的

1. **`T+1` 是理论值，不可执行。** 它假设你在涨停当天收盘价买入——涨停封死时买不进。
   真正可执行的入场是 **`T+1(开)`：次日开盘买入**。判断策略好坏请看这一列。
2. **A 组包含一字板**，一字板更买不进，会高估涨停基线。
3. 未复权，除权日有噪声（占比很小）。
4. **A3/A4 的"龙头"用成交额分位代理**，不是真正的题材龙头——
   成交额只反映"资金关注度"，不反映"纯度/封板质量"。
5. C 组（信号池）样本只有 8 个信号日，**统计上不显著**，只能看方向。
""")
    print(df.to_string(index=False))
    print(f"\n已写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
