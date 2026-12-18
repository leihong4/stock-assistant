# -*- coding: utf-8 -*-
"""题材内龙头排序（Leader Ranker）v0 —— 日线代理版

核心思路（2026-11-30 与用户对齐）：
  「龙头」不是一只票的绝对分，而是**同一个题材内的锦标赛名次**。
  所以输出的是「龙头 / 二线 / 跟风」三层，不是 0-100 的打分。
  绝对分一定会饱和（今天 37 只涨停 m_score 全 100），名次不会。

口径随场合切换（见 regime.py）：
  R1 连跌  → 不看题材，出「抱团榜」：抗跌 + 缩量 + 贴 60 日高 + 大市值 + 低换手
  R2 修复  → 关联性优先：封死质量（一字+低换手）+ 纯度 + 资金，**连板只占 10%**
  R3 题材  → 题材内最强：连板高度 + 封死质量 + 成交额 + 涨幅
  R0/R4    → 用 R3 口径，但只做提示（退潮期不追）

数据边界（必须说清）：
  · 题材名单来自 ths_reason（同花顺涨停原因），**只覆盖涨停/炸板/跌停股**；
    不涨停的题材成员看不到 → 「板块宽度」暂时算不出来，等 concept_member 入库后补。
  · 首封时间 fbt / 封单 fund 只有 zt_pool 的 16 天（11-02~11-23），这里用「一字/涨停」代理。

用法：python scripts/leader.py --date 2026-11-27 [--top 5] [--write]
"""
from __future__ import annotations

import argparse
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import regime as RG  # noqa: E402
from scan import norm_theme, THEME_BLACKLIST, THEME_RULES  # noqa: E402

MAIN_THEMES = {name for _, name in THEME_RULES}   # 归一后的 8 条主线

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- 数据

def load_day(con, date: str) -> pd.DataFrame:
    return con.execute("""
        SELECT b.code, m.name, b.pct, b.amount, b.turnover, b.close, b.float_mv,
               coalesce(z.is_zt, FALSE)   AS is_zt,
               coalesce(z.is_yizi, FALSE) AS is_yizi,
               coalesce(z.is_zb, FALSE)   AS is_zb,
               coalesce(z.lbc, 0)         AS lbc
        FROM bar_daily b
        JOIN stk_meta m ON m.code = b.code
        LEFT JOIN zt_derived z ON z.code = b.code AND z.date = b.date
        WHERE b.date = ?
    """, [date]).df()


def load_hist(con, date: str, days: int = 95) -> pd.DataFrame:
    """近 N 日行情 → 每只票：5日涨幅、量能比、距 60 日高"""
    start = (pd.Timestamp(date) - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    h = con.execute("""
        SELECT code, date, close, amount
        FROM bar_daily WHERE date <= ? AND date >= ?
        ORDER BY code, date
    """, [date, start]).df()
    if h.empty:
        return pd.DataFrame(columns=["code", "ret5", "vol_r5", "dist60", "ret20"])

    def _one(s: pd.Series) -> float:
        return s.iloc[-1]

    g = h.groupby("code", sort=False)
    close = g["close"]
    amt = g["amount"]
    n = close.size()
    out = pd.DataFrame({
        "ret5": close.apply(lambda s: s.iloc[-6] if len(s) >= 6 else float("nan")),
        "ret20": close.apply(lambda s: s.iloc[-21] if len(s) >= 21 else float("nan")),
        "hi60": close.apply(lambda s: s.iloc[-60:].max()),
        "amt_prev": amt.apply(lambda s: s.iloc[-6:-1].mean() if len(s) >= 6 else float("nan")),
        "close_last": close.last(),
        "amt_last": amt.last(),
        "n": n,
    })
    out["ret5"] = out["close_last"] / out["ret5"] - 1
    out["ret20"] = out["close_last"] / out["ret20"] - 1
    out["dist60"] = out["close_last"] / out["hi60"] - 1
    out["vol_r5"] = out["amt_last"] / out["amt_prev"]
    return out.reset_index()[["code", "ret5", "ret20", "dist60", "vol_r5"]]


def load_themes(con, date: str):
    """当日题材成员（归一后） + 近 15 日题材出现天数 + **纯度**

    纯度（= 关联性/正宗度的可算代理）：这只票当天的多个涨停理由，有多少比例落在**同一条主线**上。
      · 常山北明 11-27：华为昇腾 + 算力 + 词元工厂 → 归一后全是「算力·华为链」→ 纯度 1.0（正宗）
      · 证通电子 11-27：算力租赁 + 数据中心 + 金融科技 → 跨两条线 → 纯度 0.5（一半在蹭）
    这是"业务专注度"的可算近似，不依赖 L2，也不依赖我人工拍脑袋。
    """
    start = (pd.Timestamp(date) - pd.Timedelta(days=21)).strftime("%Y-%m-%d")
    raw = con.execute("""
        SELECT date, code, reason FROM ths_reason
        WHERE date <= ? AND date >= ?
    """, [date, start]).df()
    if raw.empty:
        return pd.DataFrame(columns=["theme", "code", "purity"]), {}
    raw["date"] = raw["date"].astype(str)
    rec = []
    for d, c, r in zip(raw["date"], raw["code"], raw["reason"]):
        for t in [x.strip() for x in str(r or "").split("+") if x.strip()]:
            if t in THEME_BLACKLIST:
                continue
            rec.append((d, norm_theme(t), c))
    m = pd.DataFrame(rec, columns=["date", "theme", "code"]).drop_duplicates()
    if m.empty:
        return pd.DataFrame(columns=["theme", "code", "purity"]), {}
    per_day = m.groupby(["theme", "date"])["code"].nunique().reset_index(name="n")
    theme_days = per_day[per_day["n"] >= 3].groupby("theme")["date"].nunique().to_dict()

    n_theme = m.groupby(["date", "code"])["theme"].nunique().rename("n_theme").reset_index()
    cur = m[m["date"] == date][["theme", "code"]].drop_duplicates()
    cur = cur.merge(n_theme[n_theme["date"] == date].drop(columns=["date"]), on="code", how="left")
    cur["purity"] = 1.0 / cur["n_theme"].clip(lower=1)
    return cur[["theme", "code", "purity"]], theme_days


def rk(s: pd.Series) -> pd.Series:
    """百分位 0-1，越大越好；全相同时给 0.5"""
    if s.notna().sum() == 0:
        return pd.Series(0.5, index=s.index)
    return s.rank(pct=True).fillna(0.5)


def score_r3(d: pd.DataFrame) -> pd.Series:
    """题材主升：连板高度 + 封死质量 + 成交额 + 涨幅"""
    q = pd.Series(0.0, index=d.index)
    q += 0.30 * rk(d["lbc"])
    q += 0.25 * (d["is_yizi"].astype(float) * 0.7 + d["is_zt"].astype(float) * 0.3)
    q += 0.25 * rk(d["amount"])
    q += 0.20 * rk(d["pct"])
    return q


def score_r2(d: pd.DataFrame) -> pd.Series:
    """修复反弹：关联性 + 封死质量 + 资金，连板只做小幅正向

    封死质量按用户 2026-11-30 的纠正：一字 = 没人卖 = 最强，
    且**换手越低越强**（一字 + 低换手 = 筹码锁死）；换手板高换手反而是分歧。
    """
    sealed = d["is_yizi"].astype(float) * (1.0 - rk(d["turnover"])) \
        + d["is_zt"].astype(float) * 0.30
    q = pd.Series(0.0, index=d.index)
    q += 0.40 * sealed.clip(0, 1)
    q += 0.30 * d["purity"].fillna(0.5)          # 正宗度：理由全落在一条主线上才算龙头
    q += 0.20 * rk(d["amount"])
    q += 0.10 * rk(d["lbc"])                     # 修复日 2 板 > 1 板，但不许压过封死质量
    return q


def score_r1(d: pd.DataFrame, market_ret5: float) -> pd.Series:
    """连跌抱团：抗跌 + 缩量 + 贴 60 日高 + 大市值 + 低换手"""
    excess = d["ret5"].fillna(0) - market_ret5
    q = pd.Series(0.0, index=d.index)
    q += 0.35 * rk(excess)
    q += 0.20 * rk(-d["vol_r5"].fillna(1.0))
    q += 0.20 * rk(d["dist60"].fillna(-1.0))
    q += 0.15 * rk(d["float_mv"].fillna(0))
    q += 0.10 * rk(-d["turnover"].fillna(0))
    return q


# ---------------------------------------------------------------- 主流程

def run(date: str, top: int = 5, write: bool = False, force: str = "",
        focus: str = "") -> int:
    con = RG.connect_ro()
    try:
        reg = RG.get_regime(con, date)
        if force:
            reg = dict(reg)
            reg["code"] = force
            reg["name"] = RG.REGIMES.get(force, force)
            reg["why"] = f"人工指定口径（原判 {RG.get_regime(con, date)['code']}）"
        day = load_day(con, date)
        hist = load_hist(con, date)
        members, theme_days = load_themes(con, date)
    finally:
        con.close()

    if day.empty:
        print(f"{date} 日K未入库")
        return 1
    d = day.merge(hist, on="code", how="left")
    market_ret5 = float(d["ret5"].median()) if d["ret5"].notna().any() else 0.0

    lines = [f"# {date} 龙头排序（场合 {reg['code']} {reg['name']}）", "",
             f"场合依据：{reg['why']}", ""]

    if reg["code"] == "R1":
        cand = d[(d["amount"] >= 1e8) & d["ret5"].notna()].copy()
        cand["_q"] = score_r1(cand, market_ret5)
        cand = cand.sort_values("_q", ascending=False).head(top * 2)
        lines += [f"## 抱团榜（连跌期：抗跌+缩量+贴高；全市场 5 日中位 {market_ret5*100:+.1f}%）", "",
                  "| 名次 | 名称 | 代码 | 5日超额 | 量能比 | 距60日高 | 换手 | 成交额(亿) |",
                  "|---|---|---|---|---|---|---|---|"]
        for i, (_, r) in enumerate(cand.iterrows(), 1):
            lines.append(
                f"| {i} | {r['name']} | {r['code']} | "
                f"{(r['ret5'] - market_ret5)*100:+.1f}% | {r['vol_r5']:.2f} | "
                f"{r['dist60']*100:+.1f}% | {r['turnover']:.1f}% | {r['amount']/1e8:.2f} |")
        print("\n".join(lines))
        _maybe_write(date, lines, write)
        return 0

    if members.empty:
        print(f"{date} 没有题材数据（ths_reason 未入库）——先跑 ths_reason --date {date}")
        return 1

    m = members.merge(d, on="code", how="inner")
    m["purity"] = m["purity"].fillna(1.0)

    rows = []
    for theme, g in m.groupby("theme"):
        # 央企/上海国资/金融科技 这类标签不是主线，家数再大也只当噪声
        if len(g) < 3 or (theme not in MAIN_THEMES and len(g) < 15):
            continue
        g = g.copy()
        if reg["code"] == "R2":
            g["_q"] = score_r2(g)
        else:
            g["_q"] = score_r3(g)
        g = g.sort_values("_q", ascending=False)
        for i, (_, r) in enumerate(g.iterrows(), 1):
            tier = "龙头" if i == 1 else ("二线" if i <= 3 else "跟风")
            rows.append({
                "theme": theme, "n": len(g), "rank": i, "tier": tier,
                "name": r["name"], "code": r["code"], "lbc": int(r["lbc"]),
                "yizi": "一字" if r["is_yizi"] else ("涨停" if r["is_zt"] else
                        ("炸板" if r["is_zb"] else f"{r['pct']:+.1f}%")),
                "amt": r["amount"] / 1e8, "q": round(float(r["_q"]) * 100, 1),
                "cov": round(float(r["purity"]), 2),
            })
    res = pd.DataFrame(rows)
    if res.empty:
        print("没有 >=3 只的题材")
        return 1
    res = res.sort_values(["n", "theme", "rank"], ascending=[False, True, True])

    tsum = res[res["rank"] == 1][["theme", "n"]].drop_duplicates()
    lines[2:2] = [f"题材数 {len(tsum)}，其中涨停≥3 家的 {len(tsum)} 个。", ""]
    for _, t in tsum.iterrows():
        sub = res[res["theme"] == t["theme"]].head(top)
        lines += [f"## {t['theme']}（{t['n']} 家）", "",
                  "| 名次 | 层 | 名称 | 连板 | 状态 | 成交额(亿) | 纯度 | 得分 |",
                  "|---|---|---|---|---|---|---|---|"]
        for _, r in sub.iterrows():
            lines.append(f"| {r['rank']} | {r['tier']} | {r['name']} | {r['lbc']} | "
                         f"{r['yizi']} | {r['amt']:.2f} | {r['cov']} | {r['q']} |")
        lines.append("")

    if focus:
        key = focus.strip()
        hit = res[res["code"] == key]
        if hit.empty:
            hit = res[res["name"].str.contains(key, na=False)]
        if hit.empty:
            lines += [f"【{focus}】不在当日题材名单里（ths_reason 只覆盖涨停/炸板/跌停股）", ""]
        else:
            lines += ["## 指定票的名次", ""]
            for _, r in hit.iterrows():
                lines.append(f"- {r['theme']}：{r['name']} 第 {r['rank']} 名（{r['tier']}），"
                             f"{r['lbc']} 板 {r['yizi']}，成交 {r['amt']:.2f} 亿，得 {r['q']}")

    print("\n".join(lines))
    _maybe_write(date, lines, write)
    return 0


def _maybe_write(date: str, lines: list, write: bool):
    if not write:
        return
    p = os.path.join(ROOT, "outputs", f"leader_{date}.md")
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\n已写 {p}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--force-regime", default="", choices=["", "R0", "R1", "R2", "R3", "R4"],
                    help="人工指定口径，用来对比不同场合会选出不同的龙头")
    ap.add_argument("--focus", default="", help="看指定票（代码或名字）在题材里排第几")
    a = ap.parse_args()
    return run(a.date, a.top, a.write, a.force_regime, a.focus)


if __name__ == "__main__":
    sys.exit(main())
