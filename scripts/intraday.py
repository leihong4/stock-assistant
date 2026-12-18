# -*- coding: utf-8 -*-
"""
单只个股分时图（价格 + 均价 + 成交量）
用法：
    python intraday.py 002086                 # 最近交易日
    python intraday.py 002086 --date 2026-11-20
    python intraday.py 300058 002724 --date 2026-11-20 --out outputs/x.png
数据：腾讯分时（当日，含盘后定价）→ 历史日期回退新浪1分钟K
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
plt.rcParams["axes.unicode_minus"] = False


def get_series(code: str, date: str | None) -> tuple[pd.DataFrame, str]:
    c = feed.norm(code)
    d = date or feed.latest_trade_date().strftime("%Y-%m-%d")
    m = feed.minute(c)
    if not m.empty and m.attrs.get("date", "").replace("-", "") == d.replace("-", ""):
        return m[["时间", "价格", "成交量手", "成交额"]].copy(), "腾讯分时"
    # 历史日期：新浪1分钟K
    k = feed.sina_min_kline(c, 1, 1600)
    if k.empty:
        raise RuntimeError("无分钟数据")
    k = k[k["日期"].dt.strftime("%Y-%m-%d") == d].copy()
    if k.empty:
        raise RuntimeError(f"{d} 无分钟数据（新浪仅约6个交易日）")
    k["时间"] = k["日期"].dt.strftime("%H:%M")
    k = k.rename(columns={"收盘": "价格", "成交量": "成交量手"})
    k["成交额"] = None
    return k[["时间", "价格", "成交量手"]], "新浪1分钟K"


def plot(code: str, date: str | None = None, out: str | None = None) -> str:
    c = feed.norm(code)
    q = feed.quote([c]).iloc[0]
    px, src = get_series(c, date)
    prev = float(q["昨收"])
    px = px.copy()
    px["涨幅"] = (px["价格"] / prev - 1) * 100
    vwap = (px["价格"] * px["成交量手"]).cumsum() / px["成交量手"].cumsum()

    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(11, 6.4), sharex=True,
                                  gridspec_kw={"height_ratios": [3, 1]})
    ax.plot(px["时间"], px["涨幅"], color="#d62728", lw=1.4, label="涨幅")
    ax.plot(px["时间"], (vwap / prev - 1) * 100, color="#1f77b4", lw=1.0, ls="--", label="均价")
    ax.axhline(0, color="#888", lw=0.8, ls=":")
    ax.set_ylabel("相对昨收 %")
    ax.set_title(f"{q['名称']}({c[2:]}) {date or '最新交易日'} 分时 · "
                 f"收{q['现价']} ({q['涨跌幅']:+.2f}%) · 源:{src}", fontsize=12)
    ax.legend(loc="upper left", fontsize=9)
    ax.grid(alpha=.25)
    # 涨跌幅轴按 A 股习惯上红下绿
    lo = min(px["涨幅"].min(), -0.5) - 0.5
    hi = max(px["涨幅"].max(), 0.5) + 0.5
    ax.set_ylim(lo, hi)

    colors = ["#d62728" if p >= 0 else "#2ca02c" for p in px["涨幅"].diff().fillna(0)]
    ax2.bar(px["时间"], px["成交量手"], color=colors, width=0.8)
    ax2.set_ylabel("成交量(手)")
    ax2.grid(alpha=.25)
    ax2.set_xticks([t for t in px["时间"] if t in
                    ("09:30", "10:00", "10:30", "11:00", "11:30",
                     "13:30", "14:00", "14:30", "15:00")])
    for a in (ax, ax2):
        a.tick_params(axis="x", rotation=0, labelsize=9)

    if out is None:
        dstr = date.replace("-", "") if date else feed.latest_trade_date().strftime("%Y%m%d")
        out = os.path.join(feed.OUT_DIR, f"intraday_{q['名称']}_{c[2:]}_{dstr}.png")
    fig.tight_layout()
    fig.savefig(out, dpi=130)
    plt.close(fig)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="+")
    ap.add_argument("--date", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    for i, c in enumerate(a.codes):
        out = a.out if (a.out and len(a.codes) == 1) else None
        print(plot(c, a.date, out))
