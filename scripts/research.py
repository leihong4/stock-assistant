# -*- coding: utf-8 -*-
"""
研究/回测：从 DuckDB 出统计，不碰原始行情。
用法：
    python research.py --task m1        # 首板次日溢价（封单/首封时间/市值）
    python research.py --task regime    # 市场环境对涨停溢价的影响
    python research.py --sql "select ..."  # 临时查询
"""
from __future__ import annotations

import argparse
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
plt.rcParams["axes.unicode_minus"] = False

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "outputs")
os.makedirs(OUT, exist_ok=True)


def load(con) -> pd.DataFrame:
    df = con.execute("SELECT * FROM feat_zt WHERE next_close_ret IS NOT NULL").df()
    df["date"] = pd.to_datetime(df["date"])
    # T+1 开盘买入、收盘卖出
    df["intraday_ret"] = df["next_close_ret"] - df["next_open_gap"]
    return df


def describe(df: pd.DataFrame, by: str, label: str, min_n: int = 5) -> pd.DataFrame:
    g = df.groupby(by, observed=True).agg(
        样本=("code", "size"),
        次日高开率=("next_open_gap", lambda s: (s > 0).mean() * 100),
        平均高开=("next_open_gap", "mean"),
        高开中位=("next_open_gap", "median"),
        次日涨停率=("next_zt", "mean"),
        次日全天收益=("next_close_ret", "mean"),
        开盘买入收益=("intraday_ret", "mean"),
        胜率_开盘买=("intraday_ret", lambda s: (s > 0).mean() * 100),
    ).reset_index()
    g["次日涨停率"] = (g["次日涨停率"] * 100).round(1)
    num = ["次日高开率", "平均高开", "高开中位", "次日全天收益", "开盘买入收益", "胜率_开盘买"]
    g[num] = g[num].round(2)
    g = g.rename(columns={by: label})
    return g[g["样本"] >= min_n].sort_values("样本", ascending=False)


def task_m1(con):
    df = load(con)
    lines = ["# M1 首板次日溢价（管道验证）", ""]
    lines.append(f"- 样本区间：{df['date'].min():%Y-%m-%d} ~ {df['date'].max():%Y-%m-%d}")
    lines.append(f"- 样本数：{len(df)}（涨停样本，含连板）")
    lines.append(f"- 交易日数：{df['date'].nunique()}")
    lines.append("> 样本太小（涨停池历史上限约15个交易日），**只能验证管道，不能当结论**。")
    lines.append("")

    # 1 首板 vs 连板
    df["类型"] = np.where(df["lbc"] == 1, "首板", np.where(df["lbc"] >= 2, "连板", "?"))
    t1 = describe(df, "类型", "类型")
    lines += ["## 1. 首板 vs 连板", "", t1.to_markdown(index=False), ""]

    # 2 首封时间
    t2 = describe(df[df["lbc"] == 1], "fbt_bucket", "首封时间")
    order = ["09:35前", "09:35-10:00", "10:00-10:30", "10:30-11:00",
             "11:00-13:00", "13:00-15:00", "尾盘"]
    t2["_o"] = t2["首封时间"].map({k: i for i, k in enumerate(order)})
    t2 = t2.sort_values("_o").drop(columns="_o").reset_index(drop=True)
    lines += ["## 2. 首板 · 按首封时间", "", t2.to_markdown(index=False), ""]

    # 3 封单比五分位
    d = df[df["lbc"] == 1].copy()
    d = d[d["fund_ratio"].notna() & (d["fund_ratio"] > 0)]
    if len(d) >= 30:
        d["封单比档"] = pd.qcut(d["fund_ratio"], 5, labels=["Q1最低", "Q2", "Q3", "Q4", "Q5最高"])
        t3 = describe(d, "封单比档", "封单比档")
        t3["_o"] = t3["封单比档"].map({"Q1最低": 1, "Q2": 2, "Q3": 3, "Q4": 4, "Q5最高": 5})
        t3 = t3.sort_values("_o").drop(columns="_o").reset_index(drop=True)
        lines += ["## 3. 首板 · 按封单比（封单额/流通市值）五分位", "",
                  t3.to_markdown(index=False), ""]

    # 4 流通市值
    d2 = df[df["lbc"] == 1].copy()
    d2["市值档"] = pd.cut(d2["float_mv"] / 1e8, bins=[0, 30, 60, 120, 300, 1e9],
                        labels=["<30亿", "30-60亿", "60-120亿", "120-300亿", ">300亿"])
    t4 = describe(d2, "市值档", "流通市值")
    lines += ["## 4. 首板 · 按流通市值", "", t4.to_markdown(index=False), ""]

    # 5 行业
    t5 = describe(df, "industry", "行业", min_n=8).head(10)
    lines += ["## 5. 按行业（样本≥8）", "", t5.to_markdown(index=False), ""]

    md = "\n".join(lines)
    p_md = os.path.join(OUT, "research_m1.md")
    open(p_md, "w", encoding="utf-8").write(md)

    # 图
    fig, axes = plt.subplots(1, 2, figsize=(13, 4.6))
    if len(t2):
        ax = axes[0]
        x = np.arange(len(t2))
        ax.bar(x - 0.2, t2["次日高开率"], 0.4, label="次日高开率%", color="#d62728")
        ax.bar(x + 0.2, t2["次日涨停率"], 0.4, label="次日涨停率%", color="#1f77b4")
        ax.set_xticks(x); ax.set_xticklabels(t2["首封时间"], rotation=35, fontsize=8)
        ax.set_title(f"首板：按首封时间（n={len(df[df.lbc==1])}）", fontsize=11)
        ax.legend(fontsize=8); ax.grid(axis="y", alpha=.25)
    if len(d) >= 30:
        ax = axes[1]
        x = np.arange(len(t3))
        ax.bar(x - 0.2, t3["次日高开率"], 0.4, label="次日高开率%", color="#d62728")
        ax.bar(x + 0.2, t3["胜率_开盘买"], 0.4, label="次日开盘买胜率%", color="#ff7f0e")
        ax.set_xticks(x); ax.set_xticklabels(t3["封单比档"], rotation=20, fontsize=8)
        ax.set_title("首板：按封单比五分位", fontsize=11)
        ax.legend(fontsize=8); ax.grid(axis="y", alpha=.25)
    fig.suptitle("M1 首板次日溢价（样本仅15个交易日，仅验证管道）", fontsize=12)
    fig.tight_layout()
    png = os.path.join(OUT, "research_m1.png")
    fig.savefig(png, dpi=130, bbox_inches="tight")
    plt.close(fig)

    print(md)
    print("\n图:", png)


def task_regime(con):
    m = con.execute("SELECT * FROM market_daily ORDER BY date").df()
    z = con.execute("SELECT date, count(*) zt FROM zt_pool GROUP BY 1").df()
    f = load(con)
    f["date"] = f["date"].dt.date
    agg = f.groupby("date").agg(样本=("code", "size"),
                                次日高开率=("next_open_gap", lambda s: (s > 0).mean() * 100),
                                平均高开=("next_open_gap", "mean")).reset_index()
    out = agg.merge(m[["date", "zt_n", "dt_n", "zb_n", "max_lbc", "sh_pct"]], on="date", how="left")
    out["涨停/跌停比"] = (out["zt_n"] / out["dt_n"].replace(0, np.nan)).round(2)
    out["炸板率%"] = (out["zb_n"] / (out["zt_n"] + out["zb_n"]) * 100).round(1)
    print(out.round(2).to_string(index=False))
    out.to_csv(os.path.join(OUT, "research_regime.csv"), index=False, encoding="utf-8-sig")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", default="m1")
    ap.add_argument("--sql", default="")
    a = ap.parse_args()
    con = store.connect(read_only=True)
    if a.sql:
        print(con.execute(a.sql).df().to_string(index=False))
    elif a.task == "m1":
        task_m1(con)
    elif a.task == "regime":
        task_regime(con)
    con.close()


if __name__ == "__main__":
    main()
