# -*- coding: utf-8 -*-
"""
候选池 v1 —— 规则引擎（按用户 2026-11-22 口述的经验规则重写）

规则（来自 memory/models.md R1-R5）：
  R2  流通市值 > 500 亿 不入选（可按行业调整）；成交额只做「假突破」提示，不一票否决
  R3  排序优先级：板块低位 > 龙头地位 > 封板主动性 > 席位结构
  R4  买点提示：10cm 票 +3% 左右；20cm 票 > +8% 不追；绝对龙头随时可买（需资金信号）
  R5  止盈：次日冲高回落 4%；止损 -4%；行业效应好 → 冲高卖半仓

输出不是「买入信号」，是分类后的观察清单 + 每条命中的规则。
用法：
    python candidates.py --date 2026-11-20
    python candidates.py --date 2026-11-20 --max-mv 300 --include-st
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402


def load_day(con, date: str) -> pd.DataFrame:
    df = con.execute("""
        SELECT d.code, d.name, d.close, d.pct, d.lbc, d.is_yizi, d.is_zb,
               p.fund, p.fbt, p.turnover, p.float_mv, p.industry AS em_industry,
               m.industry AS sn_industry, m.board,
               f.pct_5d, f.pct_20d, f.vol_ratio5, f.close_pos, f.float_mv_yi
        FROM zt_derived d
        LEFT JOIN zt_pool p    ON d.code = p.code AND d.date = p.date
        LEFT JOIN stk_meta m   ON d.code = m.code
        LEFT JOIN f_stock_day f ON d.code = f.code AND d.date = f.date
        WHERE d.date = ? AND d.is_zt
    """, [date]).df()
    if df.empty:
        return df
    df["industry"] = df["em_industry"].fillna(df["sn_industry"]).fillna("未分类")
    df["fund_ratio"] = (df["fund"] / df["float_mv"] * 100).round(2)
    return df


def prev_day_flags(con, date: str) -> pd.DataFrame:
    """前一日状态（用于识别反包）：跌停/炸板/大跌"""
    d = con.execute("""
        SELECT code, is_dt, is_zb, pct FROM zt_derived
        WHERE date = (SELECT max(date) FROM zt_derived WHERE date < ?)
    """, [date]).df()
    return d.rename(columns={"is_dt": "prev_dt", "is_zb": "prev_zb", "pct": "prev_pct"})


def industry_position(con, date: str) -> pd.DataFrame:
    """板块低位：各行业当日 20 日涨幅中位数 → 分位（越低=越低位）"""
    ind = con.execute("""
        SELECT m.industry,
               median(f.pct_20d) AS med_p20,
               count(*) AS n
        FROM f_stock_day f JOIN stk_meta m ON f.code = m.code
        WHERE f.date = ? AND m.industry IS NOT NULL AND f.pct_20d IS NOT NULL
        GROUP BY 1 HAVING n >= 5
    """, [date]).df()
    if ind.empty:
        return ind
    ind["ind_rank"] = ind["med_p20"].rank(pct=True)
    ind["板块低位分"] = (1 - ind["ind_rank"]).round(3)
    return ind


def enrich(con, df: pd.DataFrame, date: str, max_mv: float, include_st: bool):
    if df.empty:
        return df, {}
    df = df.merge(prev_day_flags(con, date), on="code", how="left")
    ip = industry_position(con, date)
    df = df.merge(ip[["industry", "med_p20", "板块低位分"]], on="industry", how="left")

    # 个股自身位置（20日涨幅分位，越低越好）
    df["个股低位分"] = (1 - df["pct_20d"].rank(pct=True)).round(3)
    df["板块低位分"] = df["板块低位分"].fillna(df["个股低位分"])
    df["低位综合"] = (0.6 * df["板块低位分"] + 0.4 * df["个股低位分"]).round(3)

    # 龙头地位：同板块内按 连板/首封/封单比/成交额 综合
    # 注意 pandas rank：ascending=True 时「数值越大 → 分位越高」，所以：
    #   连板/封单/成交额 越大越好 → ascending=True
    #   首封时间 越小越好（越早） → ascending=False
    def _rank(col, better_high: bool):
        return df.groupby("industry")[col].rank(ascending=better_high, pct=True, na_option="bottom")

    r_lbc = _rank("lbc", True)
    r_fbt = _rank("fbt", False)          # fbt 小=早=好，ascending=False 让最早者得 1.0
    r_fund = _rank("fund_ratio", True)
    r_amt = _rank("turnover", True)
    df["龙头分"] = ((r_lbc + r_fbt + r_fund + r_amt) / 4).round(3)
    df["板块内龙头"] = df.groupby("industry")["龙头分"].transform("max").eq(df["龙头分"])
    df["板块排名"] = df.groupby("industry")["龙头分"].rank(ascending=False, method="min").astype(int)

    # 封板主动性：封单比 + 首封时间
    r_fr = df["fund_ratio"].rank(pct=True, na_option="bottom")
    r_ft = df["fbt"].rank(ascending=True, pct=True, na_option="bottom")
    df["封板分"] = (0.6 * r_fr + 0.4 * (1 - r_ft)).round(3)

    # 席位
    lhb = con.execute("""
        SELECT code, sum(net_buy)/1e8 AS lhb_net, string_agg(explain, ' | ') AS lhb_note
        FROM lhb WHERE date = ? GROUP BY code
    """, [date]).df()
    df = df.merge(lhb, on="code", how="left")
    df["lhb_net"] = df["lhb_net"].fillna(0)
    seat = np.clip(df["lhb_net"] / 1.0, 0, 1)
    seat = np.where(df["lhb_note"].fillna("").str.contains("机构|游资"), np.minimum(seat + 0.2, 1), seat)
    df["席位分"] = pd.Series(seat).round(3)

    # 市值分
    df["市值分"] = (1 - (df["float_mv_yi"].fillna(300) / 500)).clip(0, 1).round(3)

    # 综合（R3 优先级）
    df["得分"] = (0.35 * df["低位综合"] + 0.30 * df["龙头分"] +
                0.20 * df["封板分"] + 0.10 * df["席位分"] + 0.05 * df["市值分"]).mul(100).round(1)

    # 分类
    def cat(r):
        if r["board"] in ("sz30", "sh68") or str(r["code"]).startswith(("sz30", "sh68")):
            base = "20cm"
        else:
            base = "10cm"
        if r["lbc"] >= 3:
            return f"{base}-3板以上"
        if r["lbc"] == 2:
            return f"{base}-2板"
        if (r.get("prev_dt") is True) or (r.get("prev_zb") is True) or (pd.notna(r.get("prev_pct")) and r["prev_pct"] <= -5):
            return f"{base}-反包"
        return f"{base}-首板"

    df["分类"] = df.apply(cat, axis=1)

    # 标记
    df["ST"] = df["name"].str.startswith(("ST", "*ST"))
    df["超市值"] = df["float_mv_yi"].fillna(0) > max_mv
    df["假突破"] = (df["vol_ratio5"].fillna(0) > 2.5) & (df["fund_ratio"].fillna(0) < 1)
    df["封单缺失"] = df["fund_ratio"].isna()

    # 买点提示（R4）
    def buy_hint(r):
        if r["板块内龙头"]:
            return "龙头：出现资金拉升信号可买（不必等回踩）；高开>5%仍追需减半仓"
        if r["分类"].startswith("20cm"):
            return "20cm：盘中急拉>+8%不追；等回踩分时均价"
        return "10cm：+3%左右为买点；急拉>5%不追"
    df["买点"] = df.apply(buy_hint, axis=1)

    # 过滤
    drop = df["超市值"].copy()
    if not include_st:
        drop |= df["ST"]
    info = {"total": len(df), "dropped_mv": int(df["超市值"].sum()),
            "dropped_st": int(df["ST"].sum()), "kept": int((~drop).sum())}
    return df[~drop].sort_values("得分", ascending=False).reset_index(drop=True), info


def render(df: pd.DataFrame, date: str, info: dict) -> str:
    lines = [f"# 候选池 v1（规则引擎）  {date}", "",
             "> 排序：板块低位35% + 龙头30% + 封板20% + 席位10% + 市值5%。",
             "> 过滤：流通市值 > 上限（默认500亿）、ST（可选保留）。成交额只做「假突破」提示。",
             f"> 当日涨停 {info.get('total', 0)} 只 → 剔除超市值 {info.get('dropped_mv', 0)}、ST {info.get('dropped_st', 0)} → 保留 {info.get('kept', 0)} 只。",
             "> **这是观察清单，不是买入信号。**", ""]

    for cat in ["10cm-首板", "10cm-2板", "10cm-3板以上", "10cm-反包",
                "20cm-首板", "20cm-2板", "20cm-3板以上", "20cm-反包"]:
        sub = df[df["分类"] == cat]
        if sub.empty:
            continue
        lines.append(f"## {cat}（{len(sub)} 只）")
        show = sub.head(8).copy()
        show["代码"] = show["code"].str[2:]
        show["市值亿"] = show["float_mv_yi"].round(0)
        show["封单比"] = show["fund_ratio"].round(2)
        show["20日%"] = show["pct_20d"].round(1)
        show["首封"] = show["fbt"].fillna(0).astype(int).astype(str).str.zfill(6)
        cols = ["代码", "name", "lbc", "市值亿", "封单比", "首封", "20日%", "industry",
                "板块排名", "得分"]
        show = show[cols].rename(columns={"name": "名称", "lbc": "板", "industry": "行业",
                                          "板块排名": "板块内名次"})
        lines.append(show.to_markdown(index=False))
        lines.append("")
        for _, r in sub.head(5).iterrows():
            flags = []
            if r["板块内龙头"]:
                flags.append("板块龙头")
            if r["假突破"]:
                flags.append("假突破风险")
            if r["封单缺失"]:
                flags.append("封单数据缺失(超出15日窗口)")
            if r["ST"]:
                flags.append("ST")
            lines.append(f"- **{r['name']}** {r['得分']}分：{r['买点']}"
                         + (f"；{'、'.join(flags)}" if flags else ""))
        lines.append("")

    lines += ["## 交易纪律（用户规则）",
              "- 止盈：次日冲高回落 4% 卖出；止损：-4%。",
              "- 行业效应好、行情预期强：冲高卖半仓，留半仓尾盘看。",
              f"- 生成时间 {datetime.now():%Y-%m-%d %H:%M}；数据：本地库（推导涨停 + 池子 + 龙虎榜）。"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--max-mv", type=float, default=500)
    ap.add_argument("--include-st", action="store_true")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    con = store.connect(read_only=True)
    date = a.date or con.execute("SELECT max(date) FROM zt_derived").fetchone()[0].strftime("%Y-%m-%d")
    raw = load_day(con, date)
    if raw.empty:
        print(f"{date} 无涨停")
        return
    df, info = enrich(con, raw, date, a.max_mv, a.include_st)
    md = render(df, date, info)
    out = a.out or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "outputs", f"candidates_v1_{date.replace('-', '')}.md")
    open(out, "w", encoding="utf-8").write(md)
    print(md)
    print("\n已写入", out)
    con.close()


if __name__ == "__main__":
    main()
