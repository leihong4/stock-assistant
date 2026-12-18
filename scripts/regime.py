# -*- coding: utf-8 -*-
"""场合判定（regime）：选股之前先回答「今天是什么场合」

用户 2026-11-30 口述：龙头标准随场合变——
  · 全市连跌   → 龙头是抱团股（抗跌、缩量、贴高、大市值、低换手），不看涨停
  · 修复反弹   → 抱团瓦解，龙头是「关联性最强」的个股（正宗度），不是最高板
  · 题材主升   → 龙头是题材内最强（连板高度 + 封死质量 + 成交额 + 分歧日强度）
所以不能一个权重通吃，必须先判场合再选口径。

判据只用可观测数据：涨停/跌停/炸板家数、中位涨幅、最高连板、赚钱效应。
不靠人每天口述——人只在事后纠正标签（见 docs/复盘喂养.md）。

R1 连跌抱团 / R2 修复反弹 / R3 题材主升 / R4 退潮分歧 / R0 震荡
"""
from __future__ import annotations

import os
import sys
import time

import duckdb
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "db", "market.duckdb")

REGIMES = {
    "R1": "连跌·抱团",
    "R2": "修复·关联性",
    "R3": "题材·内最强",
    "R4": "退潮·分歧",
    "R0": "震荡·中性",
}


def connect_ro(tries: int = 200, wait: float = 0.3):
    """只读连接，带重试（引擎随时占着写锁）"""
    last = None
    for _ in range(tries):
        try:
            return duckdb.connect(DB, read_only=True)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(wait)
    raise RuntimeError(f"打不开库: {last}")


def _live_stats(con, date: str):
    """当日还没入库时，用 live_quote 现算市场统计"""
    df = con.execute("""
        SELECT q.code, q.pct,
               coalesce(m.ind_sw, m.industry) AS ind,
               CASE WHEN substr(q.code,1,2) = 'bj' THEN 30
                    WHEN substr(q.code,3,2) IN ('30','68') THEN 20 ELSE 10 END AS lim
        FROM live_quote q LEFT JOIN stk_meta m ON q.code = m.code
        WHERE q.date = ?
    """, [date]).df()
    if df.empty:
        return None
    zt = int((df["pct"] >= df["lim"] - 0.3).sum())
    dt = int((df["pct"] <= -(df["lim"] - 0.3)).sum())
    return {
        "date": date, "zt_n": zt, "dt_n": dt, "zb_n": None,
        "max_lbc": None, "median_pct": round(float(df["pct"].median()), 2),
        "up_n": int((df["pct"] > 0).sum()), "down_n": int((df["pct"] < 0).sum()),
        "live": True,
    }


def get_regime(con, date: str) -> dict:
    """返回 {code, name, feats, why}"""
    hist = con.execute("""
        SELECT date, up_n, down_n, zt_n, dt_n, zb_n, max_lbc, median_pct
        FROM market_daily WHERE date <= ? ORDER BY date DESC LIMIT 9
    """, [date]).df()

    today = None
    prev = []
    if not hist.empty and str(hist["date"].iloc[0])[:10] == date:
        today = hist.iloc[0].to_dict()
        prev = hist.iloc[1:].to_dict("records")
    else:
        live = _live_stats(con, date)
        if live is None:
            return {"code": "R0", "name": REGIMES["R0"], "feats": {}, "why": "无市场数据"}
        today = live
        prev = hist.to_dict("records")

    def _v(k, default=0.0):
        v = today.get(k)
        return default if v is None or v != v else float(v)

    zt, dt, med = _v("zt_n"), _v("dt_n"), _v("median_pct")
    zb = today.get("zb_n")
    zbr = (float(zb) / zt) if (zb is not None and zt) else None
    prev5 = prev[:5]
    zt_ma5 = pd.Series([r["zt_n"] for r in prev5 if r["zt_n"] is not None]).mean() \
        if prev5 else float("nan")
    med_ma5 = pd.Series([r["median_pct"] for r in prev5 if r["median_pct"] is not None]).mean() \
        if prev5 else float("nan")
    prev3_med_min = min([r["median_pct"] for r in prev[:3]
                         if r["median_pct"] is not None], default=float("nan"))

    feats = {
        "zt_n": zt, "dt_n": dt, "zb_ratio": round(zbr, 2) if zbr is not None else None,
        "median_pct": med, "zt_ma5": None if zt_ma5 != zt_ma5 else round(zt_ma5, 1),
        "med_ma5": None if med_ma5 != med_ma5 else round(med_ma5, 2),
        "prev3_med_min": None if prev3_med_min != prev3_med_min else round(prev3_med_min, 2),
        "max_lbc": today.get("max_lbc"),
    }

    # 闸门按「先退潮、再修复、再连跌、再题材」的顺序判，避免一条规则通吃
    if zbr is not None and zbr >= 0.35 and dt >= 25 and zt_ma5 == zt_ma5 and zt < zt_ma5 * 0.7:
        return {"code": "R4", "name": REGIMES["R4"], "feats": feats,
                "why": f"炸板率{zbr:.0%}、跌停{dt:.0f}家、涨停{zt:.0f}少于5日均{zt_ma5:.0f}"}
    if (prev3_med_min == prev3_med_min and prev3_med_min <= -1.0
            and zt_ma5 == zt_ma5 and zt >= max(60, 1.8 * zt_ma5) and med > 0.8):
        return {"code": "R2", "name": REGIMES["R2"], "feats": feats,
                "why": f"近3日最差中位{prev3_med_min:+.2f}%，今日涨停{zt:.0f}（5日均{zt_ma5:.0f}）、中位{med:+.2f}%"}
    if (med_ma5 == med_ma5 and med_ma5 <= -2.0) or dt >= 40:
        return {"code": "R1", "name": REGIMES["R1"], "feats": feats,
                "why": f"5日中位均值{med_ma5:+.2f}%、跌停{dt:.0f}家"}
    if zt >= 80 and med > 0.5:
        return {"code": "R3", "name": REGIMES["R3"], "feats": feats,
                "why": f"涨停{zt:.0f}家、中位{med:+.2f}%、最高{feats['max_lbc']}板"}
    return {"code": "R0", "name": REGIMES["R0"], "feats": feats,
            "why": f"涨停{zt:.0f}家、中位{med:+.2f}%，无明确场合"}


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    a = ap.parse_args()
    con = connect_ro()
    try:
        date = a.date or str(con.execute("SELECT max(date) FROM market_daily").fetchone()[0])[:10]
        r = get_regime(con, date)
    finally:
        con.close()
    print(f"{date} → {r['code']} {r['name']}  （{r['why']}）")
    for k, v in r["feats"].items():
        print(f"  {k:14s} {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
