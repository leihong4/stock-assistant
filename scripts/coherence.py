# -*- coding: utf-8 -*-
"""
板块/主题「协同度」分析
—— 判断一组股票是同涨同跌的板块行为，还是各自为战。

指标：
  平均相关  组内 1 分钟收益率两两相关的均值（>0.5 强协同，0.2~0.5 弱协同）
  同向率    组内个股同分钟涨跌方向一致的占比
  龙头      当日涨幅最大者；「启动时间」为首次涨幅>+5% 的分钟
  分歧度    收盘涨跌幅的标准差（越大越分化）
  量能比    当日成交额 / 前5日平均成交额

用法：
    python coherence.py --codes 002086,002724,600467 --date 2026-11-20 --name 海洋系
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
plt.rcParams["axes.unicode_minus"] = False


def load_intraday(codes: list[str], date: str) -> pd.DataFrame:
    """取指定日 1 分钟收盘序列（新浪优先，覆盖约6个交易日）"""
    frames = []
    for c in codes:
        c = feed.norm(c)
        df = feed.sina_min_kline(c, scale=1, datalen=1600)
        if df.empty:
            continue
        d = str(date)
        df = df[df["日期"].dt.strftime("%Y-%m-%d") == d]
        if df.empty:
            continue
        df = df.copy()
        df["代码"] = c
        frames.append(df[["日期", "代码", "收盘", "成交量"]])
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    out["时间"] = out["日期"].dt.strftime("%H:%M")
    return out


def prev_close(codes: list[str]) -> dict:
    q = feed.quote(codes)
    return dict(zip(q["代码"], q["昨收"]))


def coherence(codes: list[str], date: str, name: str = "", out_dir: str | None = None) -> dict:
    codes = [feed.norm(c) for c in codes]
    out_dir = out_dir or feed.OUT_DIR

    px = load_intraday(codes, date)
    if px.empty:
        raise RuntimeError(f"{date} 无分钟数据（新浪分钟历史约 6 个交易日）")

    pv = prev_close(codes)
    px["涨幅"] = px.apply(lambda r: (r["收盘"] / pv.get(r["代码"], np.nan) - 1) * 100, axis=1)
    wide = px.pivot_table(index="时间", columns="代码", values="涨幅", aggfunc="last")
    wide = wide.sort_index()

    # 1分钟收益率
    rets = wide.diff().dropna(how="all")
    corr = rets.corr()

    # 平均相关 / 同向率
    vals = corr.values[np.triu_indices_from(corr.values, k=1)]
    avg_corr = float(np.nanmean(vals)) if len(vals) else np.nan
    signs = np.sign(rets.dropna())
    same = []
    for i in range(signs.shape[1]):
        for j in range(i + 1, signs.shape[1]):
            a, b = signs.iloc[:, i], signs.iloc[:, j]
            m = (a != 0) & (b != 0)
            if m.sum():
                same.append(float((a[m] == b[m]).mean()))
    same_rate = float(np.mean(same)) if same else np.nan

    # 收盘表现
    last = wide.dropna(how="all").ffill().iloc[-1]
    q = feed.quote(codes).set_index("代码")
    summary = pd.DataFrame({
        "名称": q["名称"], "收盘涨幅": last, "换手率": q["换手率"], "量比": q["量比"],
        "成交额万": q["成交额万"],
    }).sort_values("收盘涨幅", ascending=False)

    # 启动时间：首次涨幅>5%
    start = {}
    for c in wide.columns:
        s = wide[c].dropna()
        hit = s[s > 5]
        start[c] = hit.index[0] if len(hit) else "-"

    # 量能比（当日成交额/前5日均额）
    vol_ratio = {}
    for c in codes:
        k = feed.daily(c, 8)
        if len(k) < 6:
            vol_ratio[c] = np.nan
            continue
        today_amt = q.loc[c, "成交额万"] * 1e4 if c in q.index else np.nan
        prev5 = k["成交量"].iloc[-6:-1].mean()
        vol_ratio[c] = (q.loc[c, "成交量手"] / prev5) if c in q.index and prev5 else np.nan

    result = {
        "date": date, "name": name or ",".join(codes), "n": len(wide.columns),
        "avg_corr": avg_corr, "same_rate": same_rate,
        "dispersion": float(np.nanstd(last.values)),
        "summary": summary, "corr": corr, "wide": wide,
        "start": start, "vol_ratio": vol_ratio,
    }
    result["score"] = _score(avg_corr, same_rate, result["dispersion"])

    # ---------- 绘图
    fig, axes = plt.subplots(1, 3, figsize=(18, 5.4),
                             gridspec_kw={"width_ratios": [2.2, 1, 1]})
    ax = axes[0]
    for c in wide.columns:
        nm = summary.loc[c, "名称"] if c in summary.index else c
        ax.plot(wide.index, wide[c], label=f"{nm}", lw=1.4)
    ax.axhline(0, color="#999", lw=0.8, ls="--")
    ax.set_title(f"{name} {date} 分时协同（相对昨收%）", fontsize=12)
    ax.set_xticks([x for x in wide.index if x in ("09:30", "10:00", "10:30", "11:00",
                                                  "11:30", "13:30", "14:00", "14:30", "15:00")])
    ax.tick_params(axis="x", rotation=45, labelsize=8)
    ax.legend(fontsize=7, ncol=2, loc="upper left")
    ax.grid(alpha=.25)

    ax = axes[1]
    im = ax.imshow(corr.values, cmap="RdYlGn", vmin=-1, vmax=1)
    labels = [summary.loc[c, "名称"][:4] if c in summary.index else c for c in corr.columns]
    ax.set_xticks(range(len(labels))); ax.set_xticklabels(labels, rotation=60, fontsize=7)
    ax.set_yticks(range(len(labels))); ax.set_yticklabels(labels, fontsize=7)
    ax.set_title(f"1分钟收益相关（均值 {avg_corr:.2f}）", fontsize=11)
    plt.colorbar(im, ax=ax, fraction=0.046)

    ax = axes[2]
    s2 = summary.iloc[::-1]  # 让涨幅最大的显示在最上方
    colors = ["#d62728" if v > 0 else "#2ca02c" for v in s2["收盘涨幅"]]
    ax.barh(s2["名称"], s2["收盘涨幅"], color=colors, height=0.65)
    ax.axvline(0, color="#333", lw=0.8)
    ax.set_title("收盘涨跌幅 %", fontsize=11)
    ax.tick_params(labelsize=8)
    ax.grid(axis="x", alpha=.25)
    lo, hi = float(s2["收盘涨幅"].min()), float(s2["收盘涨幅"].max())
    pad = max(1.0, (hi - lo) * 0.18)
    ax.set_xlim(min(lo - pad, -1.0), max(hi + pad, 1.0))
    for i, v in enumerate(s2["收盘涨幅"]):
        ax.text(v + (0.15 if v >= 0 else -0.15) * pad, i, f"{v:+.1f}", va="center",
                ha="left" if v >= 0 else "right", fontsize=8)

    fig.suptitle(f"{name or ''} 协同度 {result['score']:.0f}/100 "
                 f"| 同向率 {same_rate:.0%} | 分歧度 {result['dispersion']:.1f}",
                 fontsize=13, y=1.02)
    fig.tight_layout()
    safe = "".join(ch for ch in (name or "group") if ch.isalnum() or ch in "-_")
    png = os.path.join(out_dir, f"coherence_{safe}_{date.replace('-', '')}.png")
    fig.savefig(png, dpi=130, bbox_inches="tight")
    plt.close(fig)
    result["png"] = png

    # CSV
    result["summary"].to_csv(os.path.join(out_dir, f"coherence_{safe}_{date.replace('-', '')}.csv"),
                             encoding="utf-8-sig")
    return result


def _score(avg_corr: float, same_rate: float, dispersion: float) -> float:
    """协同度 0~100：相关性和同向率越高、分歧越小，分越高"""
    corr_s = np.clip((avg_corr + 0.2) / 1.0, 0, 1)
    same_s = np.clip((same_rate - 0.45) / 0.4, 0, 1)
    disp_s = np.clip(1 - dispersion / 8, 0, 1)
    return round(100 * (0.45 * corr_s + 0.35 * same_s + 0.20 * disp_s), 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", required=True)
    ap.add_argument("--date", default="")
    ap.add_argument("--name", default="")
    a = ap.parse_args()
    codes = [x for x in a.codes.replace("，", ",").split(",") if x.strip()]
    date = a.date or feed.latest_trade_date().strftime("%Y-%m-%d")
    r = coherence(codes, date, a.name)
    pd.set_option("display.width", 200)
    print(r["summary"].to_string())
    print(f"\n平均相关 {r['avg_corr']:.2f} | 同向率 {r['same_rate']:.0%} | "
          f"分歧度 {r['dispersion']:.2f} | 协同度 {r['score']}/100")
    print("首次涨幅>5% 时间:", r["start"])
    print("量能比(当日/前5日均量):", {k: round(v, 2) for k, v in r["vol_ratio"].items()})
    print("图:", r["png"])


if __name__ == "__main__":
    main()
