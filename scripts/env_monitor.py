# -*- coding: utf-8 -*-
"""
环境监控：板块情绪温度 + 题材跷跷板 + 金融/大盘领先滞后
- 题材日收益：新浪行业 49 个（成员从新浪板块成分拉取，缓存）
- 温度：主板/创业板/科创板/北交所 涨停数 z-score
用法：
    python env_monitor.py --build      # 抓成员 + 建 theme_daily
    python env_monitor.py --report     # 输出 JSON（outputs/env.json）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed   # noqa: E402
import store  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMBERS = os.path.join(BASE, "data", "theme_members.json")
ENV_JSON = os.path.join(BASE, "outputs", "env.json")


def build_members():
    out = {}
    boards = feed.sina_boards("hy")
    for _, r in boards.iterrows():
        try:
            mem = feed.sina_board_members(r["板块代码"], max_pages=6)
            out["行业:" + r["板块名称"]] = mem["代码"].tolist()
        except Exception as e:  # noqa: BLE001
            print("member fail", r["板块名称"], str(e)[:40])
        time.sleep(0.1)
    # 几个关键概念
    gn = feed.sina_boards("gn")
    want = ["机器人概念", "军工航天", "光伏概念", "锂电池", "新能源", "白酒概念", "民营银行"]
    for name in want:
        hit = gn[gn["板块名称"] == name]
        if len(hit):
            try:
                mem = feed.sina_board_members(hit.iloc[0]["板块代码"], max_pages=6)
                out["概念:" + name] = mem["代码"].tolist()
            except Exception as e:  # noqa: BLE001
                print("member fail", name, str(e)[:40])
    json.dump(out, open(MEMBERS, "w", encoding="utf-8"), ensure_ascii=False)
    print("themes:", len(out))


def build_theme_daily(con):
    members = json.load(open(MEMBERS, encoding="utf-8"))
    rows = []
    for theme, codes in members.items():
        if not codes:
            continue
        ph = ",".join("?" * len(codes))
        df = con.execute(f"""
            SELECT date, median(pct) AS ret, count(*) FILTER (WHERE is_zt) AS zt
            FROM zt_derived WHERE code IN ({ph}) GROUP BY date
        """, codes).df()
        if df.empty:
            continue
        df["theme"] = theme
        rows.append(df)
    d = pd.concat(rows, ignore_index=True)
    d["date"] = pd.to_datetime(d["date"]).dt.date
    con.execute("DROP TABLE IF EXISTS theme_daily")
    con.register("_t", d)
    con.execute("CREATE TABLE theme_daily AS SELECT * FROM _t")
    con.unregister("_t")
    print("theme_daily:", len(d), "行", d["theme"].nunique(), "个题材")


def board_temps(con):
    b = con.execute("""
        SELECT date,
          count(*) FILTER (WHERE is_zt AND (code LIKE 'sh60%' OR code LIKE 'sz00%')) AS main,
          count(*) FILTER (WHERE is_zt AND code LIKE 'sz30%') AS cyb,
          count(*) FILTER (WHERE is_zt AND code LIKE 'sh68%') AS kcb,
          count(*) FILTER (WHERE is_zt AND code LIKE 'bj%') AS bj
        FROM zt_derived GROUP BY date ORDER BY date
    """).df()
    b["date"] = pd.to_datetime(b["date"])
    out = {}
    for col, name in [("main", "主板"), ("cyb", "创业板"), ("kcb", "科创板"), ("bj", "北交所")]:
        s = b.set_index("date")[col]
        last = s.iloc[-1]
        mean20 = s.iloc[-21:-1].mean()
        std20 = s.iloc[-21:-1].std() or 1
        z = (last - mean20) / std20
        out[name] = {"zt": int(last), "mean20": round(float(mean20), 1), "z": round(float(z), 2),
                     "hot": bool(z >= 1.5)}
    return out, b


def seesaw(con, topn=5):
    t = con.execute("SELECT date, theme, ret FROM theme_daily WHERE theme LIKE '行业:%'").df()
    t["date"] = pd.to_datetime(t["date"])
    piv = t.pivot_table(index="date", columns="theme", values="ret")
    mkt = con.execute("SELECT date, median_pct m FROM market_daily").df()
    mkt["date"] = pd.to_datetime(mkt["date"])
    piv = piv.join(mkt.set_index("date"), how="left")
    excess = piv.drop(columns=["m"]).sub(piv["m"], axis=0)   # 剔除大盘 beta，才是真跷跷板
    rets = excess.tail(21)
    corr = rets.corr()
    pairs = []
    cols = list(corr.columns)
    for i in range(len(cols)):
        for j in range(i + 1, len(cols)):
            c = corr.iloc[i, j]
            if c <= -0.35:
                a, b = cols[i], cols[j]
                last = piv.iloc[-1]
                pairs.append({"a": a.replace("行业:", ""), "b": b.replace("行业:", ""),
                              "corr20": round(float(c), 2),
                              "today_a": round(float(last[a]), 2) if pd.notna(last[a]) else None,
                              "today_b": round(float(last[b]), 2) if pd.notna(last[b]) else None,
                              "divergence": abs(float(last[a] - last[b])) if pd.notna(last[a]) and pd.notna(last[b]) else None})
    pairs.sort(key=lambda x: x["corr20"])
    return pairs[:topn]


def lead_lag(con):
    """金融行业 vs 上证：检验金融是否领先大盘"""
    t = con.execute("SELECT date, ret FROM theme_daily WHERE theme='行业:金融行业'").df()
    t["date"] = pd.to_datetime(t["date"])
    idx = con.execute("SELECT date, pct AS mkt FROM idx_daily WHERE index_code='sh000001'").df()
    idx["date"] = pd.to_datetime(idx["date"])
    d = t.merge(idx, on="date").set_index("date").sort_index()
    d["ex"] = d["ret"] - d["mkt"]
    d["ex5"] = d["ex"].rolling(5).sum()
    d["m5"] = d["mkt"].rolling(5).sum()
    out = {}
    for k in (-2, -1, 0, 1, 2):
        # k>0：金融 5 日超额领先大盘 k 日
        out[k] = round(float(d["ex5"].corr(d["m5"].shift(-k))), 3)
    return {"corr5": out, "note": "5日窗口；k>0 表示金融领先大盘 k 日"}


def build_boards(con):
    temps, _ = board_temps(con)
    return temps


def report(con):
    temps = build_boards(con)
    pairs = seesaw(con)
    ll = lead_lag(con)
    last = con.execute("SELECT max(date) d FROM theme_daily").fetchall()[0][0]
    out = {"date": str(last), "temps": temps, "seesaw": pairs, "lead_lag": ll}
    os.makedirs(os.path.dirname(ENV_JSON), exist_ok=True)
    json.dump(out, open(ENV_JSON, "w", encoding="utf-8"), ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False, indent=1)[:2000])
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    con = store.connect()
    if a.build:
        build_members()
        build_theme_daily(con)
    if a.report or not a.build:
        report(con)
    con.close()
