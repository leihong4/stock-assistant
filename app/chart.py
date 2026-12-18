# -*- coding: utf-8 -*-
"""K线图生成（PNG，缓存）"""
from __future__ import annotations

import os
import sys
import hashlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import store  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
plt.rcParams["axes.unicode_minus"] = False

CACHE = os.path.join(store.BASE, "outputs", "kline_cache")
os.makedirs(CACHE, exist_ok=True)


def kline_png(code: str, days: int = 60) -> str:
    key = hashlib.md5(f"{code}_{days}".encode()).hexdigest()[:10]
    out = os.path.join(CACHE, f"{code}_{days}_{key}.png")
    if os.path.exists(out) and os.path.getmtime(out) > os.path.getmtime(store.DB_PATH):
        return out
    con = store.connect()
    df = con.execute("""
        SELECT date, open, high, low, close, volume, pct FROM bar_daily
        WHERE code = ? ORDER BY date DESC LIMIT ?
    """, [code, days]).df()
    if df.empty:
        con.close(); return ""
    df = df.sort_values("date").reset_index(drop=True)
    df["date"] = pd.to_datetime(df["date"])
    for n in (5, 10, 20):
        df[f"ma{n}"] = df["close"].rolling(n).mean()
    con.close()

    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(9, 4.8), sharex=True,
                                  gridspec_kw={"height_ratios": [3, 1]})
    x = np.arange(len(df))
    for i, r in df.iterrows():
        color = "#f6465d" if r["close"] >= r["open"] else "#2ebd85"
        ax.plot([i, i], [r["low"], r["high"]], color=color, lw=0.9)
        ax.add_patch(plt.Rectangle((i - 0.3, min(r["open"], r["close"])), 0.6,
                                   abs(r["close"] - r["open"]) or 0.001,
                                   color=color))
    for n, c in [(5, "#ffd166"), (10, "#8ecae6"), (20, "#b388ff")]:
        ax.plot(x, df[f"ma{n}"], lw=1, color=c, label=f"MA{n}")
    ax.legend(fontsize=8, loc="upper left")
    ax.grid(alpha=.15)
    ax.set_title(f"{code}  近{days}日", fontsize=11)
    ax2.bar(x, df["volume"], color=["#f6465d" if c >= o else "#2ebd85"
                                    for c, o in zip(df["close"], df["open"])], width=0.7)
    ax2.grid(alpha=.15)
    step = max(len(df) // 6, 1)
    ax2.set_xticks(x[::step])
    ax2.set_xticklabels([d.strftime("%m-%d") for d in df["date"][::step]], fontsize=8)
    fig.tight_layout()
    fig.savefig(out, dpi=110)
    plt.close(fig)
    return out
