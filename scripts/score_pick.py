# -*- coding: utf-8 -*-
"""把「综合评分」落库到 signals（日K百分位 + 分时承接分）

为什么必须落库：
  页面上的综合分只是当下显示；不落库就没法回测验证「分时加权到底有没有提高胜率」，
  综合分就永远只是拍脑袋的 5:5。这个脚本每天收盘后跑一次，把三个分数固化进 signals，
  以后 `review.py` 的 T+1/T+3 结果就能按分数分组统计。

用法：
    python scripts/score_pick.py --date 2026-11-24
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402
from scoring import minute_score  # noqa: E402





def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    a = ap.parse_args()

    con = store.connect()
    try:
        date = a.date or str(con.execute("SELECT max(signal_date) FROM signals").fetchone()[0])[:10]
        for c, t in (("k_score", "DOUBLE"), ("m_score", "DOUBLE"), ("total", "DOUBLE")):
            con.execute(f"ALTER TABLE signals ADD COLUMN IF NOT EXISTS {c} {t}")

        df = con.execute("""
            SELECT id, code, strategy, score FROM signals WHERE signal_date = ?
        """, [date]).df()
        if df.empty:
            print(f"{date} 无信号")
            return 0

        # 每只票当日的均价/今开/量比（引擎盘中落库；收盘后取最后一轮）
        quotes = {}
        try:
            qdf = con.execute("""SELECT code, price, avg_price, open_price, vol_ratio
                                 FROM live_quote WHERE date=?""", [date]).df()
            for _, r in qdf.iterrows():
                quotes[r["code"]] = (r["price"], r["avg_price"], r["open_price"], r["vol_ratio"])
        except Exception:  # noqa: BLE001
            quotes = {}

        n = 0
        for strat, g in df.groupby("strategy"):
            ks = sorted(float(x or 0) for x in g["score"])
            for _, r in g.iterrows():
                ksc = float(r["score"] or 0)
                kpct = 100.0 * sum(1 for x in ks if x <= ksc) / max(len(ks), 1)
                q = quotes.get(r["code"])
                ms = minute_score(*q) if q and q[1] is not None else None
                total = round(0.5 * kpct + 0.5 * (ms if ms is not None else kpct), 1)
                con.execute("""UPDATE signals SET k_score=?, m_score=?, total=? WHERE id=?""",
                            [round(ksc, 2), ms, total, r["id"]])
                n += 1
        print(f"{date} 已回写综合分 {n} 条（其中 {sum(1 for _ in quotes)} 只有分时数据）")
        print(con.execute("""SELECT strategy, count(*), round(avg(total),1) AS 均综合,
                                    round(avg(m_score),1) AS 均分时
                             FROM signals WHERE signal_date=? GROUP BY 1 ORDER BY 1""",
                          [date]).df().to_string(index=False))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
