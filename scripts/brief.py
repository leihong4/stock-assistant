# -*- coding: utf-8 -*-
"""
每日复盘简报：市场温度 → 板块 → 涨停梯队 → 龙虎榜 → 自选组协同 → 风险公告
用法：python brief.py [--date 2026-11-20]
输出：outputs/brief_YYYYMMDD.md（同时打印）
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

import pandas as pd
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402

BASE = feed.BASE
RISK_KW = ["减持", "ST", "退市", "立案", "问询", "质押", "冻结", "诉讼", "预亏",
           "下修", "终止", "违规", "处罚", "风险提示", "解禁"]


def fmt_money(x: float) -> str:
    if x is None or pd.isna(x):
        return "-"
    x = float(x)
    if abs(x) >= 1e8:
        return f"{x/1e8:.2f}亿"
    if abs(x) >= 1e4:
        return f"{x/1e4:.0f}万"
    return f"{x:.0f}"


def load_groups():
    p = os.path.join(BASE, "config", "groups.yaml")
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def build(date: str | None = None) -> str:
    d = date or feed.latest_trade_date().strftime("%Y-%m-%d")
    d8 = d.replace("-", "")
    lines = [f"# A股复盘简报 {d}", ""]
    notes = []

    # 1 指数
    lines.append("## 一、市场温度")
    try:
        idx = feed.index_quote()
        for _, r in idx.iterrows():
            lines.append(f"- {r['名称']}: {r['现价']} ({r['涨跌幅']:+.2f}%)")
    except Exception as e:  # noqa: BLE001
        notes.append(f"指数失败: {e}")

    # 2 涨跌家数 + 涨停跌停
    spot = pd.DataFrame()
    try:
        spot = feed.spot_all_em()
    except Exception as e:  # noqa: BLE001
        notes.append(f"东财全市场快照失败({str(e)[:40]})，改用新浪分页")
        try:
            spot = feed.snapshot_all_sina()
        except Exception as e2:  # noqa: BLE001
            notes.append(f"新浪全市场快照也失败: {e2}")
    if not spot.empty:
        up = int((spot["涨跌幅"] > 0).sum()); dn = int((spot["涨跌幅"] < 0).sum())
        zt_n = int((spot["涨跌幅"] >= 9.8).sum()); dt_n = int((spot["涨跌幅"] <= -9.8).sum())
        lines.append(f"- 涨跌家数: {up} 涨 / {dn} 跌，中位数 {spot['涨跌幅'].median():+.2f}%")
        lines.append(f"- 涨幅≥9.8%: {zt_n} 只；跌幅≤-9.8%: {dt_n} 只")

    # 3 涨停梯队
    try:
        zt = feed.limit_up(d8)
        if not zt.empty:
            lines += ["", "## 二、涨停梯队"]
            top = zt.sort_values(["连板数", "封单额"], ascending=False).head(15)
            for _, r in top.iterrows():
                lines.append(f"- {r['名称']}({r['代码'][2:]}) {r['连板数']}板 "
                             f"{r['涨跌幅']:+.1f}% 封单{fmt_money(r['封单额'])} "
                             f"[{r['所属行业']}] 首封{r['首封时间']}")
            hi = zt[zt["连板数"] >= 3]
            if not hi.empty:
                lines.append(f"- 3板以上: {len(hi)} 只 → 最高 {int(zt['连板数'].max())} 板")
    except Exception as e:  # noqa: BLE001
        notes.append(f"涨停池失败: {e}")

    # 4 板块
    for kind, label in (("hy", "行业"), ("gn", "概念")):
        try:
            b = feed.boards(kind)
            if b.empty:
                continue
            src = b.get("数据源", pd.Series(["-"])).iloc[0]
            lines += ["", f"## 三、{label}板块（{src}）前8 / 后5"]
            for _, r in b.head(8).iterrows():
                lines.append(f"- {r['板块名称']}: {r['涨跌幅']:+.2f}% "
                             f"领涨 {r.get('领涨股','-')}")
            for _, r in b.tail(5).iterrows():
                lines.append(f"- {r['板块名称']}: {r['涨跌幅']:+.2f}%")
        except Exception as e:  # noqa: BLE001
            notes.append(f"{label}板块失败: {e}")

    # 5 龙虎榜
    try:
        lh = feed.dragon_tiger(d)
        if not lh.empty:
            lines += ["", "## 四、龙虎榜净买入前8"]
            for _, r in lh.drop_duplicates("代码").head(8).iterrows():
                lines.append(f"- {r['名称']}({r['代码'][2:]}) {r['涨跌幅']:+.1f}% "
                             f"净买{fmt_money(r['龙虎榜净买入'])} | {r['解读']}")
    except Exception as e:  # noqa: BLE001
        notes.append(f"龙虎榜失败: {e}")

    # 6 自选组
    groups = load_groups()
    lines += ["", "## 五、自选组协同"]
    for gname, codes in groups.items():
        if "指数" in gname or not codes:
            continue
        try:
            q = feed.quote(codes)
            if q.empty:
                continue
            lines.append(f"### {gname}（均 {q['涨跌幅'].mean():+.2f}%，"
                         f"上涨{int((q['涨跌幅']>0).sum())}/{len(q)}）")
            for _, r in q.iterrows():
                lines.append(f"- {r['名称']}: {r['涨跌幅']:+.2f}% 换手{r['换手率']:.1f}% "
                             f"量比{r['量比']:.1f} 额{fmt_money(r['成交额万']*1e4)}")
        except Exception as e:  # noqa: BLE001
            notes.append(f"{gname}失败: {e}")

    # 7 消息面：快讯里命中自选股/关键词
    lines += ["", "## 六、消息面（7×24 快讯命中）"]
    try:
        fn = feed.fast_news(80)
        names = set()
        for g, cs in groups.items():
            if "指数" in g:
                continue
            try:
                names |= set(feed.quote(cs)["名称"].tolist())
            except Exception:
                pass
        kw = "利好|中标|签约|合作|获批|涨价|突破|量产|订单|回购|增持"
        hit = pd.DataFrame()
        if not fn.empty:
            mask = fn["标题"].astype(str).str.contains("|".join(names), na=False) | \
                   fn["标题"].astype(str).str.contains(kw, na=False)
            hit = fn[mask].head(10)
        if hit.empty:
            lines.append("- 近80条快讯无自选股/利好关键词命中")
        else:
            for _, r in hit.iterrows():
                lines.append(f"- {str(r['时间'])[5:16]} {r['标题'][:60]}")
    except Exception as e:  # noqa: BLE001
        notes.append(f"快讯失败: {e}")

    # 8 风险公告（自选组）
    lines += ["", "## 七、风险公告扫描（自选股近30条）"]
    hits = 0
    for gname, codes in groups.items():
        if "指数" in gname:
            continue
        for c in (codes or [])[:12]:
            try:
                ann = feed.notices(c, 20)
            except Exception:
                continue
            if ann.empty:
                continue
            bad = ann[ann["标题"].str.contains("|".join(RISK_KW), na=False)]
            for _, r in bad.head(2).iterrows():
                lines.append(f"- {r['名称']} {r['公告时间'][:10]} {r['标题'][:60]}")
                hits += 1
    if not hits:
        lines.append("- 未发现关键词命中（减持/ST/立案/问询等）")

    if notes:
        lines += ["", "## 数据告警"] + [f"- {n}" for n in notes]
    lines += ["", f"> 数据源：腾讯/新浪/东方财富，生成于 {datetime.now():%Y-%m-%d %H:%M}。"
                  "不构成投资建议。"]

    md = "\n".join(lines)
    out = os.path.join(feed.OUT_DIR, f"brief_{d8}.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write(md)
    return md


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    a = ap.parse_args()
    print(build(a.date or None))
