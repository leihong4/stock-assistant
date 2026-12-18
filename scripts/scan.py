# -*- coding: utf-8 -*-
"""
每日分类扫描（盘后运行）——四类候选 + 开仓条件 + 自动写入 signals 表
    A 连板接力（二进三/三进四）
    B 二次起爆（已有涨停密度 + 缩量回踩，R24 最优组合）
    C 起爆前期（首次放量/平台/旗型）
    D 弧形爬坡（二波，R12）
用法：
    python scan.py --date 2026-11-20
    python scan.py --date 2026-11-20 --top 8 --no-record
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

BASE_SQL = """
CREATE OR REPLACE TEMP TABLE m AS
WITH b AS (
    SELECT code, date, close, open, high, low, volume, pct, turnover AS tv,
           coalesce(is_zt, FALSE) AS is_zt,
           coalesce(lbc, 0) AS lbc,
           row_number() OVER (PARTITION BY code ORDER BY date DESC) AS rn,
           avg(close) OVER (PARTITION BY code ORDER BY date ROWS BETWEEN 64 PRECEDING AND 45 PRECEDING) AS ma20_45r,
           avg(close) OVER (PARTITION BY code ORDER BY date ROWS BETWEEN 109 PRECEDING AND 90 PRECEDING) AS ma20_90r,
           avg(close) OVER (PARTITION BY code ORDER BY date ROWS BETWEEN 49 PRECEDING AND 20 PRECEDING) AS ma30_20r
    FROM (SELECT b.*, z.is_zt, z.lbc FROM bar_daily b
          LEFT JOIN zt_derived z ON b.code = z.code AND b.date = z.date
          WHERE b.date <= ? AND b.date >= ?::DATE - INTERVAL 300 DAY)
),
w AS (
    SELECT code,
           max(close) FILTER (WHERE rn = 1) AS c,
           max(open)  FILTER (WHERE rn = 1) AS o,
           max(high)  FILTER (WHERE rn = 1) AS h,
           max(low)   FILTER (WHERE rn = 1) AS l,
           max(pct)   FILTER (WHERE rn = 1) AS pct,
           max(is_zt) FILTER (WHERE rn = 1) AS is_zt,
           max(tv) FILTER (WHERE rn = 1) AS tv_d,   -- 2026-11-27：天量判定用换手率
           avg(volume) FILTER (WHERE rn <= 3) AS v3,
           avg(volume) FILTER (WHERE rn <= 5) AS v5,
           avg(volume) FILTER (WHERE rn <= 10) AS v10,
           avg(volume) FILTER (WHERE rn <= 20) AS v20,
           avg(close * volume * (CASE WHEN substr(code,1,4) = 'sh68' THEN 1 ELSE 100 END))
               FILTER (WHERE rn <= 20) / 1e8 AS amt20,
           max(close) FILTER (WHERE rn <= 20) AS hi20,
           min(close) FILTER (WHERE rn <= 20) AS lo20,
           avg(close) FILTER (WHERE rn <= 20) AS ma20,
           avg(close) FILTER (WHERE rn <= 20) AS avg_over20,
           avg(close) FILTER (WHERE rn <= 5) AS ma5,
           avg(close) FILTER (WHERE rn <= 10) AS ma10,
           avg(close) FILTER (WHERE rn <= 15) AS ma15,
           avg(close) FILTER (WHERE rn <= 30) AS ma30,
           min(close) FILTER (WHERE rn <= 30) AS lo30,
           max(lbc) FILTER (WHERE rn <= 12) AS lbc_max12,
           stddev_samp(pct) FILTER (WHERE rn <= 60) AS vol_std,
           count(*) FILTER (WHERE rn <= 10 AND is_zt) AS zt10,
           count(*) FILTER (WHERE rn <= 60 AND is_zt) AS zt60,
           avg(close * volume * 100) FILTER (WHERE rn <= 60) / 1e8 AS amt60,
           max(close) FILTER (WHERE rn = 60) AS c60,
           max(close) FILTER (WHERE rn = 6)  AS c5ago,
           max(close) FILTER (WHERE rn = 11) AS c10ago,
           max(lbc) FILTER (WHERE rn = 1) AS lbc_d,
           max(ma20_45r) FILTER (WHERE rn = 1) AS ma20_45,
           max(ma20_90r) FILTER (WHERE rn = 1) AS ma20_90,
           max(ma30_20r) FILTER (WHERE rn = 1) AS ma30_20,
           regr_r2(close, 21 - rn) FILTER (WHERE rn <= 20) AS r2_20,
           count(*) FILTER (WHERE rn <= 15 AND pct > 0) AS up15,
           count(*) FILTER (WHERE rn <= 20 AND abs(pct) >= 7) AS wild20,
           stddev_samp(volume) FILTER (WHERE rn <= 20)
               / nullif(avg(volume) FILTER (WHERE rn <= 20), 0) AS vol_cv,
           max(close) FILTER (WHERE rn = 21) AS c20ago,
           min(low) FILTER (WHERE rn <= 10) AS lo10,
           min(low) FILTER (WHERE rn <= 30) AS lo30
    FROM b GROUP BY code
),
x AS (
    SELECT w.*, m.name, m.industry, m.ind_sw,
           round((hi20 / lo20 - 1) * 100, 1) AS range20,
           round((c / ma20 - 1) * 100, 1) AS dev20,
           round((c / ma15 - 1) * 100, 1) AS dev15,
           round((c / ma30 - 1) * 100, 1) AS dev30,
           round(CASE WHEN h <= l THEN 1.0 ELSE (c - l) / nullif(h - l, 0) END, 2) AS close_pos,
           CASE WHEN h <= l THEN 1 ELSE 0 END AS yizi,     -- 一字板：换手低不是「冷」，是封死
           round((ma30 / lo30 - 1) * 100, 1) AS ma30_lo,
           round(v5 / nullif(v20, 0), 2) AS vol_ratio,
           round(v3 / nullif(v10, 0), 2) AS vol_shrink,   -- 调整段量能：近3日/近10日（<1 收缩）
           round(tv_d, 2) AS turnover,
           round((hi20 / c - 1) * 100, 1) AS dd_hi20,
           round((c / c60 - 1) * 100, 1) AS ret60,
           round((avg_over20 / nullif(ma20_45, 0) - 1) * 100, 1) AS ma20_slope1,
           round((ma20_45 / nullif(ma20_90, 0) - 1) * 100, 1) AS ma20_slope2,
           round((c / ma30 - 1) * 100, 1) AS dev30_now,
           round((ma30 / nullif(ma30_20, 0) - 1) * 100, 1) AS ma30_slope,
           round((lo10 / nullif(lo30, 0) - 1) * 100, 1) AS lo_rise,
           round((c / nullif(c20ago, 0) - 1) * 100, 1) AS ret20,
           round(vol_cv, 2) AS vol_cv_r,
           round(r2_20, 2) AS r2,
           round((c / c5ago - 1) * 100, 1) AS ret5,
           round((c / c10ago - 1) * 100, 1) AS ret10,
           coalesce(lbc_d, z.lbc) AS lbc, z.fbt,
           round(z.fund / nullif(z.float_mv, 0) * 100, 2) AS fund_ratio
    FROM w LEFT JOIN stk_meta m ON w.code = m.code
    LEFT JOIN zt_pool z ON w.code = z.code AND z.date = ?
)
SELECT x.*, percent_rank() OVER (ORDER BY amt20) AS amt_pct
FROM x
"""


def build_metrics(con, date: str) -> pd.DataFrame:
    con.execute(BASE_SQL, [date, date, date])
    df = con.execute("SELECT * FROM m").df()
    try:                       # 节奏特征（阴跌/拉升段长），H 用
        rh = rhythm_features(con, date)
        if not rh.empty:
            df = df.merge(rh, on="code", how="left")
    except Exception:          # noqa: BLE001
        pass
    return df


def board_heat(con, date: str) -> pd.DataFrame:
    return con.execute("""
        SELECT m.industry AS 板块, count(*) AS 涨停数, max(d.lbc) AS 最高板
        FROM zt_derived d JOIN stk_meta m ON d.code = m.code
        WHERE d.date = ? AND d.is_zt AND m.industry IS NOT NULL
        GROUP BY 1 ORDER BY 2 DESC
    """, [date]).df()


# 非产业题材标签（2026-11-30）：这些不是「板块」，是公司行为/财报事件，
# 家数再大也不代表资金在做主线。不剔除的话「回购 34 家」会把算力/华为链压下去。
THEME_BLACKLIST = {
    "回购", "三季报增长", "三季报", "业绩预增", "业绩增长", "年报增长", "年报预增",
    "中报增长", "扭亏", "摘帽", "壳资源", "股权转让", "实控人变更", "国资入主",
    "破产重整", "增持", "股权激励", "ST", "次新股", "注册制次新股", "破净",
    "高股息", "低价股", "小盘股", "基金重仓", "MSCI", "沪深300", "证金持股",
    "参股银行", "参股保险", "参股券商", "创投", "pre-IPO",
}


# 题材标签归一（2026-11-30）：同花顺涨停原因的标签是碎片化的——
# 「算力租赁 / 算力 / AI算力 / 华为昇腾 / 算力服务 / 液冷算力 / 国产算力 / 东数西算 / 词元 / 超节点」
# 指的是同一条主线，但会被拆成十几个小桶，每家只剩十几只。
# 不归一的话，常山北明所在的「华为昇腾」只有 18 家，比不过「人形机器人」38 家——
# 而实际上算力/华为链才是这轮的主线。按关键词先合并成大主题再统计。
THEME_RULES = [
    (("算力", "昇腾", "鲲鹏", "鸿蒙", "欧拉", "信创", "IDC", "智算", "东数西算",
      "词元", "超节点", "智算中心", "国产CPU", "AI服务器"), "算力·华为链"),
    (("PCB", "HDI", "覆铜板", "CPO", "光模块", "铜连接", "服务器电源", "液冷",
      "连接器", "散热", "交换芯片", "光通信"), "AI硬件·PCB光模块液冷"),
    (("半导体", "芯片", "存储", "封装", "光刻", "探针卡", "晶圆", "制程"), "半导体·芯片"),
    (("人形机器人", "机器人", "具身智能"), "机器人"),
    (("商业航天", "太空", "卫星", "低空经济"), "商业航天·低空"),
    (("固态电池", "锂电池", "钠电", "储能", "光伏", "风电", "氢能"), "新能源"),
    (("创新药", "医美", "减肥药", "CRO", "中药", "生物医药"), "医药"),
    (("军工", "航空发动机", "导弹", "无人机"), "军工"),
]


def norm_theme(tag: str) -> str:
    """把同花顺的细碎题材标签并成大主题；认不出的保留原样"""
    for keys, name in THEME_RULES:
        if any(k in tag for k in keys):
            return name
    return tag


def theme_heat(con, date: str, lookback: int = 5):
    """题材热度 + 持续性 + 梯度完整度（2026-11-30 按用户口径重写）

    用户 2026-11-30 的判断：「最近两个交易日都在围绕算力做反弹，半导体和机器人持续性
    存疑，华为链强度极超预期；常山北明、拓维信息、华胜天成、润和科技、慧博云通等
    **梯度完整**，热度高，资金认可。」

    所以光有「当日涨停家数」不够，还要：
      · theme_days  近 N 个交易日里，该题材涨停家数 ≥3 的天数 → 持续性（是不是主线）
      · theme_grad  该题材当日出现的板数层级数（1板/2板/3板…有几层）→ 梯度完整度
      · theme_rank  自己在该题材内按连板数的位置（0=最高板，1=次高…）→ 塔尖/中部/底部

    返回 code / theme_name / theme_n / theme_days / theme_grad / theme_max_lbc / theme_rank
    """
    empty = pd.DataFrame(columns=["code", "theme_name", "theme_n", "theme_days",
                                  "theme_grad", "theme_max_lbc", "theme_rank"])
    try:
        raw = con.execute("""
            SELECT date, code, reason FROM ths_reason
            WHERE date <= ? AND date >= (?::DATE - INTERVAL 20 DAY)
        """, [date, date]).df()
    except Exception:  # noqa: BLE001
        return empty
    if raw.empty:
        return empty
    raw["date"] = raw["date"].astype(str)
    target = str(raw["date"].max())

    rec = []
    for _, r in raw.iterrows():
        for t in [x.strip() for x in str(r["reason"] or "").split("+") if x.strip()]:
            if t in THEME_BLACKLIST:          # 公司行为/财报事件不算题材
                continue
            rec.append((r["date"], norm_theme(t), r["code"]))   # 归一成大主题
    m = pd.DataFrame(rec, columns=["date", "theme", "code"])
    if m.empty:
        return empty

    # 每个题材每天涨停家数 → 近 N 日上榜天数
    per_day = m.groupby(["theme", "date"])["code"].nunique().reset_index(name="n")
    days_cnt = per_day[per_day["n"] >= 3].groupby("theme")["date"].nunique().rename("theme_days")

    cur = m[m["date"] == target].drop_duplicates(["theme", "code"])
    if cur.empty:
        return empty
    cnt = cur.groupby("theme")["code"].nunique().rename("theme_n")
    cur = cur.merge(cnt, on="theme").merge(days_cnt, on="theme", how="left")
    cur["theme_days"] = cur["theme_days"].fillna(0).astype(int)

    try:
        lb = con.execute("SELECT code, coalesce(lbc,0) AS lbc FROM zt_derived WHERE date = ?",
                         [target]).df()
        cur = cur.merge(lb, on="code", how="left")
    except Exception:  # noqa: BLE001
        cur["lbc"] = 0
    cur["lbc"] = cur["lbc"].fillna(0)
    tmax = cur.groupby("theme")["lbc"].max().rename("theme_max_lbc")
    tgrad = cur.groupby("theme")["lbc"].nunique().rename("theme_grad")
    cur = cur.merge(tmax, on="theme").merge(tgrad, on="theme")
    cur["theme_rank"] = (cur["theme_max_lbc"] - cur["lbc"]).astype(int)   # 0=塔尖

    # 一只票可能属于多个题材：取「涨停家数最多」的主题材
    best = (cur.sort_values(["theme_n", "theme_days", "lbc"], ascending=False)
               .drop_duplicates("code"))
    return best.rename(columns={"theme": "theme_name"})[
        ["code", "theme_name", "theme_n", "theme_days", "theme_grad",
         "theme_max_lbc", "theme_rank"]]


def cat_metrics(con, date: str):
    df = build_metrics(con, date)
    heat = board_heat(con, date).set_index("板块")
    df["板块_涨停数"] = df["industry"].map(heat["涨停数"]).fillna(0)
    df["板块_最高板"] = df["industry"].map(heat["最高板"]).fillna(0)
    df["amt60_pct"] = df["amt60"].rank(pct=True)
    # 基础过滤：可交易 + 非ST + 有足够历史
    df = df[(df["amt_pct"] >= 0.10) & (df["vol_std"] >= 1.0)]
    df = df[~df["name"].fillna("").str.startswith(("ST", "*ST"))]
    df = df[df["c"] > 0]
    # 题材热度（来自同花顺涨停原因）：没数据的日期自动为空，A 类会退回其它场景
    try:
        th = theme_heat(con, date)
        if not th.empty:
            df = df.merge(th, on="code", how="left")
    except Exception:  # noqa: BLE001
        pass
    return df


def rhythm_features(con, date: str, days: int = 40) -> pd.DataFrame:
    """节奏特征（用户 2026-11-26）：阴跌为主、拉升短促，均线才会走出「三角」

    从原始日K算每只票近 40 日的：
      max_up_run  最长连续阳线     —— 上涨段不会太长（一般 ≤5 天）
      up_avg_run  阳段平均长度
      dn_avg_run  阴段平均长度     —— 阴跌更磨人，应长于阳段
    """
    df = con.execute("""
        SELECT code, date, pct FROM bar_daily
        WHERE date <= ? AND date >= ?::DATE - INTERVAL 90 DAY
        ORDER BY code, date
    """, [date, date]).df()
    if df.empty:
        return pd.DataFrame(columns=["code", "max_up_run", "up_avg_run", "dn_avg_run"])
    out = []
    for code, g in df.groupby("code", sort=False):
        p = g["pct"].tail(days).tolist()
        runs, cur, sign = [], 0, 0
        for x in p:
            if x != x:                     # NaN
                continue
            s_ = 1 if x > 0 else (-1 if x < 0 else 0)
            if s_ == sign and s_ != 0:
                cur += 1
            else:
                if sign != 0:
                    runs.append((sign, cur))
                sign, cur = s_, 1
        if sign != 0:
            runs.append((sign, cur))
        up = [c for s_, c in runs if s_ > 0]
        dn = [c for s_, c in runs if s_ < 0]
        out.append({
            "code": code,
            "max_up_run": max(up) if up else 0,
            "up_avg_run": round(sum(up) / len(up), 2) if up else 0,
            "dn_avg_run": round(sum(dn) / len(dn), 2) if dn else 0,
        })
    return pd.DataFrame(out)


def pick_H(df, con=None, date="", strong=False):
    """H 趋势套利-1：机构建仓的三角形（影石创新 2026-10~11）

    要点是「干净」：不许日K乱七八糟。
      · MA30 上翘：20 日斜率 ≥2%
      · 贴 MA30：距 MA30 −2%~+10%，且近 20 日踩过 MA30（回踩不破）
      · 低点抬高：近 10 日最低 > 近 30 日最低 +3%
      · 收敛：20 日振幅 ≤36%
      · 不是深跌反弹：60 日涨幅 ≥−20%；不追高：距 20 日高 ≤18%
      · 干净：20 日内大阴大阳（|涨跌|≥7%）≤1 次；日涨跌标准差 ≤5
      · 量能平稳：20 日成交量变异系数 ≤0.7
      · 流动性：20 日均成交额 ≥1 亿元
    """
    d = df.copy()
    d = d[d["ma30_slope"].fillna(-99) >= 2]
    d = d[d["dev30_now"].between(-2, 10)]
    d = d[d["lo_rise"].fillna(-99) > 3]
    d = d[d["range20"] <= 36]
    d = d[d["ret60"].fillna(-99) >= -20]
    d = d[d["dd_hi20"].fillna(99) <= 18]
    d = d[(d["lo20"] <= d["ma30"] * 1.03) & (d["c"] >= d["ma30"] * 0.97)]
    d = d[d["wild20"].fillna(99) <= 3]
    d = d[d["vol_std"].fillna(99) <= 5]
    d = d[d["vol_cv_r"].fillna(99) <= 0.7]
    d = d[d["amt20"].fillna(0) >= 1.0]
    # 节奏：拉升短促（≤5 天）、阴跌更磨人（阴段比阳段长），这样均线才是「磨上去」的
    d = d[d["max_up_run"].fillna(99) <= 5]
    d = d[d["dn_avg_run"].fillna(0) > d["up_avg_run"].fillna(99)]
    # 形态吻合度 0-100（只有 H 用形态评分；其他模式仍按强度排序）
    #   贴 MA30（回踩到位）35 分：越接近 +1.5% 越像「以 MA30 为底」
    #   MA30 斜率 20 分：2%~12% 最理想（太陡是加速段，归 G）
    #   低点抬高 20 分：3%~20%
    #   振幅形态 15 分：峰值在 25% 附近；<10% 是横盘不是三角形，>42% 太乱
    #   量能平稳 10 分
    r20 = d["range20"].fillna(0)
    band = ((r20 - 10).clip(0, 15) / 15) * ((42 - r20).clip(0, 17) / 17)
    fit = ((1 - (d["dev30_now"] - 1.5).clip(0, 20).abs() / 12).clip(0, 1) * 35
           + ((d["ma30_slope"] - 2).clip(0, 10) / 10).clip(0, 1) * 20
           + (d["lo_rise"].clip(3, 20) - 3).clip(0, 17) / 17 * 20
           + band.clip(0, 1) * 15
           + (1 - d["vol_cv_r"].clip(0, 1)) * 10)
    d["score"] = fit.round(1)
    return d.sort_values("score", ascending=False)


def pick_I(df, con=None, date="", strong=False):
    """I 趋势套利-2：连阳慢涨（老庄痕迹）

    不要求大涨，胜在稳：近 15 日多数收阳、每天涨幅温和、量能平、能横盘能小幅回撤。
      · 连阳：15 日内阳线 ≥9 根
      · 温和：20 日涨幅在 0~30%（不是暴涨）
      · 干净：20 日内大阴大阳 ≤1 次
      · 量能平稳：成交量变异系数 ≤0.8
      · 流动性：20 日均成交额 ≥0.8 亿元
      · 趋势向上：MA30 斜率 ≥0，现价距 MA30 0~18%
      · 不碰连板妖：10 日涨停数 ≤2
    """
    d = df.copy()
    d = d[d["up15"].fillna(0) >= 9]
    d = d[d["ret20"].fillna(-99).between(0, 30)]
    d = d[d["wild20"].fillna(99) <= 1]
    d = d[d["vol_cv_r"].fillna(99) <= 0.8]
    d = d[d["amt20"].fillna(0) >= 0.8]
    d = d[d["ma30_slope"].fillna(-99) >= 0]
    d = d[d["dev30_now"].between(0, 18)]
    d = d[d["zt10"].fillna(0) <= 2]
    d = d[d["close_pos"].fillna(0) >= 0.3]
    d = d[d["range20"].fillna(0).between(10, 60)]   # 太窄是大盘银行，太宽是妖股
    d = d[d["amt20"].fillna(999).between(0.5, 8)]   # 日成交额：有流动性但不是巨无霸
    # 排除天然不会「老庄连阳」的大盘板块
    bad = {"银行", "非银金融", "公用事业", "交通运输", "石油石化", "煤炭", "钢铁"}
    if "ind_sw" in d.columns:
        d = d[~d["ind_sw"].fillna("").isin(bad)]
    d["score"] = (d["up15"] * 3
                  + (1 - d["vol_cv_r"].clip(0, 1)) * 15
                  + d["ma30_slope"].clip(0, 8) * 2
                  + d["ret20"].clip(0, 25) * 0.4
                  + d["close_pos"] * 8)
    return d.sort_values("score", ascending=False)


def pick_A_v1(df):
    """连板接力 v1（旧）：1/2板 + 板块热度线性加分"""
    d = df[(df["lbc"].isin([1, 2])) & (df["板块_涨停数"] >= 2)].copy()
    d["score"] = (d["fund_ratio"].fillna(0).clip(0, 10) * 2 +
                  d["板块_涨停数"].clip(0, 10) +
                  (d["lbc"] == 2).astype(int) * 5)
    return d.sort_values("score", ascending=False)


def pick_A_v2(df):
    """连板接力 v2（R37 龙头分层）

    依据：45,225 样本回测——板块热度只帮龙头（1家9.65%→8+家14.06%），
    跟风在高热板块反而更差（10.00%→7.49%）。所以：
      1) 同行业内连板数最高者 = 龙头；
      2) 板块涨停数 ≥8 时**只留龙头**，跟风剔除；
      3) 板块热度只给龙头加分。
    """
    d = df[(df["lbc"].isin([1, 2])) & (df["板块_涨停数"] >= 2)].copy()
    if d.empty:
        return d
    d["is_leader"] = (d["板块_最高板"] >= 1) & (d["lbc"] >= d["板块_最高板"])
    d = d[(d["板块_涨停数"] < 8) | d["is_leader"]].copy()
    d["score"] = (d["fund_ratio"].fillna(0).clip(0, 10) * 2
                  + (d["lbc"] == 2).astype(int) * 5
                  + d["is_leader"].astype(int) * 8
                  + d["板块_涨停数"].clip(0, 10) * d["is_leader"].astype(int))
    return d.sort_values("score", ascending=False)


def pick_A_v3(df):
    """连板接力 v3（2026-11-27 按用户口径改）

    用户指出两个硬伤：
      ① v1/v2 用 `lbc.isin([1,2])`——3 板以上的龙头（金牛化工 3 板）直接被排除，
         可「连板接力」本来就是要接 2→3、3→4；
      ② 要求 `板块_涨停数 >= 2`——独立走强的票（证通电子 板块只有 1 家涨停）被排除。
    并且用户明确：**A 类的买点就是涨停打板，不能等回踩**（回踩是二波 F 的事）。

    v3 改法：
      · 门槛：`lbc` 在 1~6 板之间，板块至少 1 家涨停（不再卡 2）
      · 评分：连板高度（接力核心）> 板块热度 > 封单强度 > 龙头地位 > 收盘强度 > 换手健康
      · 页面「买点」列对 A 类改为「涨停打板」
    """
    d = df[df["lbc"].fillna(0).between(1, 6) & (df["板块_涨停数"].fillna(0) >= 1)].copy()
    if d.empty:
        return d
    d["is_leader"] = (d["板块_最高板"].fillna(0) >= 1) & (d["lbc"] >= d["板块_最高板"].fillna(0))
    tv = d["turnover"].map(turnover_quality) if "turnover" in d.columns else 0.0
    d["score"] = (d["lbc"].clip(0, 6) * 8                     # 连板高度：接力核心
                  + d["板块_涨停数"].clip(0, 12) * 2           # 板块热度
                  + d["fund_ratio"].fillna(0).clip(0, 10) * 2  # 封单强度
                  + d["is_leader"].astype(int) * 10            # 龙头地位
                  + d["close_pos"].fillna(0) * 5               # 收盘强度（越贴涨停越好）
                  + tv)
    return d.sort_values("score", ascending=False)


def pick_A_v4(df):
    """连板接力 v4（2026-11-27 按用户口述：A 类不是一个模式，是几种场景）

    用户原话要点：
      「A 类下有很多个模式啊，比如高度板带动的补涨龙；竞争关系下的留强去弱；
        独立行情的小票连板；周期更替的去高标找低位等等，所以涨停次数和行业强度
        都只能作为参考，甚至不同情况下的评分不一定方向一致，要综合多方面因素来看，
        之前的硬限制是我的疏忽。」

    所以 v4 不再用「板块涨停≥2」「连板高度」这类硬门槛，而是**并算四种场景分，
    取最高的一档**，并把命中的场景标签一起返回（页面上会标出来）：

      S1 补涨龙   板块有 3 板以上的高标，本票是 1~2 板 → 空间大、位置低、封单好
      S2 留强去弱 本票就是板块最高板（龙头），且同板块有 3 家以上涨停 → 封单/首封/收盘强度
      S3 独立连板 板块只有 1~2 家涨停，但自己 2 板以上 → 连板高度/封单/位置
      S4 高低切   板块有 4 板以上高标，本票低位（ret60≤40）刚启动 → 周期更替

    注意「方向不一定一致」：S1/S4 里位置低是加分，S2 里位置高（更强）才是加分，
    所以每个场景单独写评分，不能混成一个公式。
    """
    d = df[df["lbc"].fillna(0) >= 1].copy()      # 只在今天涨停的票里选（打板前提）
    if d.empty:
        return d
    lbc = d["lbc"].fillna(0).clip(0, 8)
    hot = d["板块_涨停数"].fillna(0).clip(0, 15)
    top = d["板块_最高板"].fillna(0).clip(0, 10)
    fr = d["fund_ratio"].fillna(0).clip(0, 10)
    cp = d["close_pos"].fillna(0).clip(0, 1)
    dev20 = d["dev20"].fillna(0)
    ret60 = d["ret60"].fillna(0)
    tv = d["turnover"].map(turnover_quality) if "turnover" in d.columns else 0.0
    if "yizi" in d.columns:
        # 一字板换手天然很低，不能按「偏冷」扣分——缩量封死是最强形态
        tv = tv.where(d["yizi"] != 1, 8.0)
    early = (pd.to_numeric(d["fbt"], errors="coerce").fillna(999999) <= 103000).astype(int)

    # S1 补涨龙：有 5 板以上的高标、自己在低位（越低越好）——用户 2026-11-27 要求至少 5 板
    s1 = (top * 6 + hot * 2.5 + (2 - lbc).clip(0, 2) * 5 + fr * 2
          + (30 - dev20.clip(-30, 30)) * 0.2 + early * 2)
    m1 = (top >= 5) & (lbc <= 2)

    # S2 留强去弱：自己就是最高板（越强越好）
    s2 = (lbc * 8 + hot * 2 + fr * 3 + cp * 10 + early * 4)
    m2 = (lbc >= top) & (hot >= 3)

    # S3 独立连板：板块冷，自己硬连
    s3 = lbc * 9 + fr * 3 + tv + (30 - dev20.clip(-30, 30)) * 0.15 + d["zt10"].fillna(0) * 2
    m3 = (hot <= 2) & (lbc >= 2)

    # S4 高低切：板块高标很高、本票低位刚启动（周期更替）
    s4 = (top * 4 + (60 - ret60.clip(0, 60)) * 0.3 + lbc * 5 + cp * 8 + tv
          + (dev20 <= 15).astype(int) * 5)
    m4 = (top >= 4) & (lbc <= 2) & (ret60 <= 40)

    # S5 题材主升（2026-11-30 按用户口径重写）
    #   用户：「最近两个交易日都在围绕算力做反弹…华为链强度极超预期，常山北明、拓维信息、
    #   华胜天成、润和科技、慧博云通等梯度完整，热度高，资金认可。」
    #   → 不再要求「自己必须是题材最高板」（那样 18 家里 16 家 1 板全被排除），
    #     改成「题材热度 + 持续性 + 梯度完整度 + 自己在塔尖/中部/底部的位置」。
    thn = d["theme_n"].fillna(0) if "theme_n" in d.columns else pd.Series(0, index=d.index)
    tdy = d["theme_days"].fillna(0) if "theme_days" in d.columns else pd.Series(0, index=d.index)
    tgd = d["theme_grad"].fillna(0) if "theme_grad" in d.columns else pd.Series(0, index=d.index)
    trk = d["theme_rank"].fillna(9) if "theme_rank" in d.columns else pd.Series(9, index=d.index)
    pos_pt = (trk == 0) * 12 + (trk == 1) * 6 + (trk == 2) * 3      # 塔尖/次高/第三层
    yz = d["yizi"] if "yizi" in d.columns else pd.Series(0, index=d.index)
    s5 = (thn.clip(0, 25) * 1.6          # 热度（封顶，避免一家独大）
          + tdy.clip(0, 5) * 10          # 持续性：主线 vs 一日游
          + tgd.clip(0, 5) * 8           # 梯度完整度：板数层次越多越像主线
          + pos_pt                       # 自己在题材阶梯里的位置
          + lbc.clip(0, 8) * 4
          + cp * 8                       # 收盘强度（一字板现在=1.0）
          + yz * 4                       # 一字板＝封死，同分时优先
          + tv)
    m5 = thn >= 5

    sc = pd.DataFrame({
        "S1补涨": s1.where(m1),
        "S2留强": s2.where(m2),
        "S3独立": s3.where(m3),
        "S4高低切": s4.where(m4),
        "S5题材龙头": s5.where(m5),
    }).fillna(float("-inf"))                                   # 避免 idxmax 全 NA 告警
    d["scenario"] = sc.idxmax(axis=1)
    d["score"] = sc.max(axis=1)
    base = lbc * 4 + hot * 1.5 + fr * 2 + cp * 6 + tv          # 哪种场景都不像时的中性分
    miss = d["score"] == float("-inf")
    d.loc[miss, "score"] = base[miss]
    d.loc[miss, "scenario"] = "S0通用"
    return d.sort_values("score", ascending=False)


def pick_A(df):
    """线上使用版本：指向 v4（2026-11-27 多场景；v1/v2/v3 保留供回测对照）"""
    return pick_A_v4(df)


def pick_B_v1(df, strong=False):
    """B 二次起爆 v1（原线上版）：涨停密度>=2 + 当日缩量 + 高振幅 + 当日止跌承接"""
    d = df[(df["zt10"] >= 2) & (df["vol_ratio"] <= 1.0) & (df["range20"] >= 30)].copy()
    # 承接过滤：当天不能是大阴线，且收盘不能贴地（拓山重工 11-20 就死在这里）
    d = d[(d["pct"] >= -3) & ((d["pct"] > 0) | (d["close_pos"] >= 0.35))]
    if strong:
        d = d[(d["dev15"] >= -2) & (d["dev15"] <= 8)]
    else:
        d = d[d["dev20"] >= -8]
    d["score"] = d["zt10"] * 10 + (1.2 - d["vol_ratio"]) * 20 + d["range20"] / 5
    return d.sort_values("score", ascending=False)


def pick_B_v2(df, strong=False):
    """B 二次起爆 v2（2026-11-27 按用户口述改）

    用户原话要点：
      · B 要的正是「涨停密度高 + 缩量调整 + 贴均线反复」之后再次启动的强势股；
      · 正常情况下会缩量调整、回撤一定程度；但极强的连回撤都不深、均线赶不上就再启动，
        这说明资金极度看好（卡莱特 11-26：dd_hi20 只有 1.0%，贴着 20 日高横盘后突破）；
      · 排除浅回撤的理由是怕做双头套人——但「贴高/创新高 + 当日放量」本身就是已突破的证据。

    v1 的问题是「回撤深浅」只出现在 F 里当硬门槛（4~32%），浅回撤反而被排除；
    且 v1 评分 = zt10*10 + (1.2-vol_ratio)*20 + range20/5，全是「过去多强」的代理，
    完全不含位置/回撤，于是涨透了的票（东方海洋 ret60 +118%、换手 41.7% 天量）照样排第 2。

    v2 改法：
      硬门槛：zt10>=2（涨停密度）、lbc_max12>=2（有过连板）、dev20>=-8（不深跌）、pct>=0（当日不跌）
      评分主轴换成「浅回撤 + 贴高确认」，缩量退为加分项，并加入换手率天量扣分：
        score = zt10*4 + (20-dd_hi20)*1.5 + (dd<=3 贴高 +12)
                + (1.5-vol_ratio)*12 + (pct>=3 +6) + turnover_quality
    """
    d = df[(df["zt10"] >= 2) & (df["lbc_max12"] >= 2)].copy()
    # 正在连板中的票归 A 类（连板接力），B 是「二次起爆」，不该和 A 抢同一批
    if "lbc" in d.columns:
        d = d[d["lbc"].fillna(0) <= 1]
    if strong:
        d = d[(d["dev15"] >= -2) & (d["dev15"] <= 12)]
    else:
        d = d[d["dev20"] >= -8]
    d = d[d["pct"] >= 0]
    if d.empty:
        return d
    tv = d["turnover"].map(turnover_quality) if "turnover" in d.columns else 0.0
    shrink = d["vol_shrink"] if "vol_shrink" in d.columns else d["vol_ratio"]
    d["score"] = (d["zt10"].clip(0, 4) * 4                    # 涨停密度（封顶 4，别让"已经涨很多"通吃）
                  + (20 - d["dd_hi20"].clip(0, 20)) * 1.5      # 回撤越浅越高（主轴，封顶 30）
                  + (d["dd_hi20"] <= 3).astype(int) * 12      # 贴高/创新高：已突破，不是双头
                  + (1.4 - shrink).clip(0, 1.2) * 15          # 调整段缩量（近3日/近10日）
                  + (d["pct"] >= 3).astype(int) * 6           # 当日再启动
                  + tv)
    return d.sort_values("score", ascending=False)


def pick_B(df, strong=False):
    """线上版本：指向 B_v2（2026-11-27 用户口径；与 B_v1 的对照回测见 journal）"""
    return pick_B_v2(df, strong)


def vol_quality(vr):
    """量能趋势分。输入是 vol_ratio = 5 日均量 / 20 日均量（**不是当日量比**，2026-11-27 更正）

    用户口径：成交量温和放大的更加分；缩量不一定差；适当放量大多数情况好。
      <0.6 明显缩量 -4 | 0.6~1.0 略缩量 +2 | 1.0~2.5 温和放大 +14
      2.5~4.0 明显放大 +8 | 4.0~6.0 偏大 -2 | >6.0 量能失控 -8
    「突然爆天量」看的是换手率，用 turnover_quality()，两者不要混。
    """
    try:
        v = float(vr)
    except (TypeError, ValueError):
        return 0.0
    if v != v:              # NaN
        return 0.0
    if v < 0.6:
        return -4.0
    if v < 1.0:
        return 2.0
    if v <= 2.5:
        return 14.0
    if v <= 4.0:
        return 8.0
    if v <= 6.0:
        return -2.0
    return -8.0


def turnover_quality(tv):
    """换手率分。用户 2026-11-27 口径：「一板 35% 以上换手就是天量」，
    二十多的换手挺正常（不是天量）。

      <1  冷清 0 | 1~3 偏冷 +2 | 3~8 正常 +5 | 8~25 活跃健康 +8
      25~35 偏热 +0 | >35 天量·出货嫌疑 -12
    """
    if tv is None:
        return 0.0
    try:
        v = float(tv)
    except (TypeError, ValueError):
        return 0.0
    if v != v:
        return 0.0
    if v < 1:
        return 0.0
    if v < 3:
        return 2.0
    if v < 8:
        return 5.0
    if v <= 25:
        return 8.0
    if v <= 35:
        return 0.0
    return -12.0


def pick_C_v1(df):
    """C 起爆前期 v1（原线上版）：当日放量 + 前期不热 + 位置适中"""
    d = df[(df["pct"] >= 5) & (df["vol_ratio"] >= 1.5) & (df["zt10"] <= 1)].copy()
    d = d[(d["range20"] <= 40) & (d["dev20"] >= -8) & (d["amt_pct"] >= 0.2)]
    d["score"] = d["vol_ratio"].clip(0, 6) * 10 + d["pct"] + d["amt_pct"] * 10
    return d.sort_values("score", ascending=False)


def pick_C_v3(df):
    """C 起爆前期 v3（2026-11-27 按用户口径改）

    · 门槛：当日涨幅≥5%、前期不热 zt10≤1、位置适中 range20≤40 & dev20≥-8
    · 成交额分位放宽 0.2 → 0.1（用户同意：起爆前也可能是突然放量）
    · 量比门槛 1.5 → 1.0（只排除明显缩量；C 的定义仍是「当日放量拉升」，
      真缩量的情形归 B 二次起爆，不在 C 里收）
    · 量能不再线性加分，改成分级评分（vol_quality）：温和放量(1~2.5)最加分、
      适当放量(2.5~4)次之、爆天量(>6)扣分——用户口径「突然爆天量肯定是差的」
    """
    d = df[(df["pct"] >= 5) & (df["vol_ratio"] >= 1.0) & (df["zt10"] <= 1)].copy()
    d = d[(d["range20"] <= 40) & (d["dev20"] >= -8) & (d["amt_pct"] >= 0.1)]
    if d.empty:
        return d
    d["vol_pt"] = d["vol_ratio"].map(vol_quality)
    # ×4 是为了让量能项仍与 pct/amt 项同一量级（原 v1 是 vol_ratio×10，最高 60）
    # 另加换手率项：用户口径「一板 35% 以上换手就是天量」，天量直接扣分
    tv = d["turnover"].map(turnover_quality) if "turnover" in d.columns else 0.0
    d["score"] = d["vol_pt"] * 4 + d["pct"] + d["amt_pct"] * 10 + tv
    return d.sort_values("score", ascending=False)


def pick_C(df):
    """线上版本：指向 C_v3（2026-11-27 用户口径；与 C_v1 的对照回测见 journal）"""
    return pick_C_v3(df)


def pick_E_v2(df, con=None, date="", strong=False):
    """E 超跌反弹 v2（用户 2026-11-23 定义）

    只做「疑似箱体底部的右侧止跌」，不做下跌中的刀；A 杀（单边深跌）一律排除。
      · 箱体收敛：20 日振幅 <=28%（排除瀑布式下跌）
      · 成本集中：MA30 贴近 30 日低点（ma30_lo <=12%）
      · 贴 MA30：dev30 在 -6%~+6%，不是深跌区
      · 波动收敛：vol_std <=6
      · 右侧确认：当日收红 或 站上 MA5（不接下跌刀）
      · 深跌上限：dd_hi20 <=35%（超过多半是 A 杀）
    """
    d = df.copy()
    d = d[d["code"].str.startswith(("sz30", "sh68"))]
    d = d[(d["ret60"] >= 25) & (d["dd_hi20"].between(5, 35))]
    d = d[d["range20"] <= 28]
    d = d[d["dev30"].between(-6, 6)]
    d = d[d["ma30_lo"] <= 12]
    d = d[d["vol_std"] <= 6]
    d = d[d["vol_ratio"] <= 0.9]
    d = d[(d["pct"] >= 0) | (d["c"] > d["ma5"])]
    d["score"] = d["dd_hi20"] * 0.4 - d["vol_ratio"] * 20 + d["zt60"].fillna(0) * 2
    return d.sort_values("score", ascending=False)


def pick_F_v2(df, con=None, date="", strong=False):
    """F 二波启动 v2（用户 2026-11-23 定义：先问「谁有资格走二波」）

    只有**曾经的强势股**才研究回撤与箱体：
      · 有强势交易期：近 60 日涨停数 >=4
      · 资金偏爱：60 日均额处于当日全市场前 30%
      · 题材共振：所在板块当日有涨停
      · 原有形态：2-4 板后回落平台、缩量、重新放量上冲
    """
    d = df.copy()
    d = d[d["lbc_max12"].between(2, 4)]
    d = d[(d["dd_hi20"].between(6, 25)) & (d["vol_ratio"].between(0.5, 1.6))]
    d = d[(d["pct"] >= 3) | (d["dev20"] >= -3)]
    d = d[d["zt60"].fillna(0) >= 4]
    d = d[d["amt60_pct"].fillna(0) >= 0.7]
    d = d[d["板块_涨停数"] >= 1]
    d["score"] = (d["lbc_max12"] * 10 + d["pct"] * 2 - d["dd_hi20"] * 0.3
                  + d["zt60"].fillna(0) * 2 + d["amt60_pct"] * 10)
    return d.sort_values("score", ascending=False)


def pick_E_v3(df, con=None, date="", strong=False):
    """E 超跌反弹 v3 = v1 + 「大趋势仍向上」（用户 2026-11-24 提议）

    要求 MA20 在过去 90 天里两段都在抬升：
      段1 = 今日MA20 / 45日前MA20 - 1 > 0
      段2 = 45日前MA20 / 90日前MA20 - 1 > 0
    逻辑：超跌反弹只做「上升趋势中的回调」，不做下跌趋势里的接刀。
    """
    d = pick_E_v1(df, con, date, strong)
    if d is None or d.empty:
        return d
    d = d[(d["ma20_slope1"] > 0) & (d["ma20_slope2"] > 0)]
    return d

def pick_F_v3(df, con=None, date="", strong=False):
    """F 二波启动 v3（按用户 2026-11-23 的口述重写）

    原则：本系统主要研究 20cm，不能用「2–4 板」这类涨停口径做硬约束。
      · 硬门槛：至少 1 个涨停（zt60>=1）+ 有过强势段（ret60>=25）+ 不破 MA30（dev30>=-5）
      · 硬门槛：资金关注度中上（60 日均额全市场前 50%）
      · 软加分：涨停个数（越多越高）、四五日 30% 左右的涨幅、板块有涨停（领头羊，锦上添花）、
                缩量、当日再启动、均线/波动收敛
      · 不要求箱体振幅——龙头也会急杀；箱体是「/ + —— + /」的收束形态，用加分体现
    """
    d = df.copy()
    d = d[d["zt60"].fillna(0) >= 1]
    d = d[(d["ret60"] >= 25) & (d["dev30"] >= -5)]
    d = d[(d["dd_hi20"].between(4, 32))]
    d = d[d["amt60_pct"].fillna(0) >= 0.5]
    if d.empty:
        return d
    score = (d["zt60"].fillna(0) * 3
             + d["vol_ratio"].clip(0, 3) * -4
             + d["pct"].clip(0, 20) * 0.5)
    # 四五日 30% 左右的涨幅（软约束：落在 20~55% 加分）
    score = score + ((d["ret5"].between(20, 55)).astype(int) * 8)
    # 板块有涨停 = 领头羊效应（加分，非必需）
    score = score + (d["板块_涨停数"] >= 1).astype(int) * 5
    # 均线与波动收敛（箱体/旗型的近似）
    score = score + ((d["vol_std"] <= 6) & (d["range20"] <= 45)).astype(int) * 5
    # 当日再启动
    score = score + (d["pct"] >= 3).astype(int) * 5
    d["score"] = score
    return d.sort_values("score", ascending=False)

def pick_E(df, con=None, date="", strong=False):
    """线上版本：**回退 v1**。E_v2（箱体+右侧确认）在样本外 2022-2024 变差
    （v1 +0.16% → v2 −0.10%），判定为同区间拟合，故不上线。"""
    return pick_E_v1(df, con, date, strong)


def pick_F_v2(df, con=None, date="", strong=False):
    """F 二波启动 v2（2026-11-27 加「透支扣分」）

    v3 的评分主体是 `zt60*3`（过去涨停越多分越高），完全不含位置/透支，
    于是已经涨透的票照样排第一：东方海洋 11-26 的 zt60=14 直接拿 42 分，
    而它当时 ret60 +117.8%、换手 41.7%（天量）、距 MA30 +38%，第二天就 −5%。
    用户 2026-11-27 质问：「他这都滞涨摸跌停了怎么还给高评价？」

    v2 在 v3 之上叠加透支惩罚（不删任何 v3 条件，只降分）：
      ret60>80 → −15，>150 再 −15；dev30>30 → −10（离 MA30 太远＝加速末端）；
      换手率用 turnover_quality：>35% 天量 −12，20~25% 正常 +8。
    """
    d = pick_F_v3(df, con, date, strong)
    if d is None or d.empty:
        return d
    d = d.copy()
    pen = (d["ret60"].gt(80).astype(int) * 15
           + d["ret60"].gt(150).astype(int) * 15
           + d["dev30"].gt(30).astype(int) * 10)
    tv_pt = d["turnover"].map(turnover_quality) if "turnover" in d.columns else 0.0
    d["score"] = d["score"] - pen + tv_pt      # 透支惩罚扣分；换手率项本身自带正负
    return d.sort_values("score", ascending=False)


def pick_F(df, con=None, date="", strong=False):
    """线上版本：指向 F_v2（2026-11-27；与 F_v3 的对照回测见 journal）"""
    return pick_F_v2(df, con, date, strong)

def seat_penalty(con, date: str) -> dict:
    """当日龙虎榜出现「砸盘王」席位的股票（R36）：{code: seat}"""
    try:
        rows = con.execute("""
            SELECT DISTINCT s.code, t.seat
            FROM lhb_seat s JOIN seat_tag t ON s.seat = t.seat
            WHERE s.date = ? AND s.side = '买入' AND s.net > 0 AND t.tag = '砸盘王'
        """, [date]).fetchall()
        return {r[0]: r[1] for r in rows}
    except Exception:  # noqa: BLE001
        return {}


def apply_seat_penalty(df, pen: dict):
    """砸盘王在榜 → 评分 -8，并标记（不删除，只降权）"""
    if df is None or df.empty or not pen:
        return df
    d = df.copy()
    hit = d["code"].isin(pen.keys())
    if not hit.any():
        return d
    d.loc[hit, "score"] = d.loc[hit, "score"] - 8
    d["seat_flag"] = ""
    d.loc[hit, "seat_flag"] = "砸盘王在榜"
    return d.sort_values("score", ascending=False)


def pick_G(df):
    """G 趋势加速（量化控盘型）：慢牛趋势 + 贴 20 日高 + 温和放量，不依赖涨停

    来源：用户点名 2026-11-23 的一批标的（德尔股份/豪恩汽电/德恩精工/奥雅股份/新锐股份），
    它们在加速启动日 zt10=0、板块涨停数=0，A–F 六类全部漏掉。
    形态：60 日涨 30%~170%、价格贴着 20 日高点、量比 1.0~3.0、当日 2%~10% 的中阳。
    """
    d = df.copy()
    d = d[(d["c"] > d["ma20"]) & (d["ma20"] > d["ma30"])]      # 多头排列
    d = d[(d["ret60"] >= 25) & (d["ret60"] <= 250)]             # 趋势已成，未走完
    d = d[(d["vol_ratio"].between(0.8, 3.0))]                   # 温和放量或缩量推升
    d["smooth"] = d["ret60"] / d["vol_std"].clip(lower=0.5)     # 趋势平滑度（量化控盘特征）
    d = d[d["smooth"] >= 3]
    # 两种子形态取并集：
    #   G1 贴高加速——价格贴着 20 日高，当日中阳
    #   G2 回踩再加速——从高点洗过 8~25%、未破 MA30，当日放量重新拉起（德尔股份 2026-11-23 就是这型）
    g1 = (d["dd_hi20"] <= 8) & d["pct"].between(2, 10.5) & (d["zt10"] <= 1)
    g2 = d["dd_hi20"].between(8, 25) & (d["dev30"] >= -2) & (d["pct"] >= 5) & (d["zt10"] <= 2)
    d = d[g1 | g2].copy()
    d["score"] = (d["smooth"].clip(0, 40) * 0.8 + (8 - d["dd_hi20"].clip(0, 8)) * 2
                  + d["vol_ratio"].clip(0, 3) * 4 + d["pct"])
    return d.sort_values("score", ascending=False)


def sentiment(con, date: str) -> dict:
    """大盘情绪：放量大涨 → 强势；否则弱势"""
    r = con.execute("""
        SELECT m.up_n, m.down_n, m.zt_n, m.dt_n, m.median_pct, m.sh_pct
        FROM market_daily m WHERE m.date=?
    """, [date]).fetchall()
    if not r:
        return {"strong": False}
    up, dn, zt, dt, med, sh = r[0]
    amt = con.execute("""
        SELECT avg(a) FROM (
            SELECT sum(close*volume*100) a FROM bar_daily WHERE date=?
        )
    """, [date]).fetchall()
    strong = bool((zt or 0) >= 60 and (med or -99) > 0.5 and (sh or -99) > 0.5 and (up or 0) > (dn or 0))
    return {"strong": strong, "up": up, "down": dn, "zt": zt, "median": med, "sh": sh}


def pick_E_v1(df, con=None, date="", strong=False):
    """E 超跌反弹（20cm 龙头）：大波段后深回撤、缩量、MA30/平台附近止跌"""
    d = df.copy()
    d = d[d["code"].str.startswith(("sz30", "sh68"))]
    d = d[(d["ret60"] >= 25) & (d["dd_hi20"].between(5, 45))]
    d = d[(d["dev30"] >= -12) & (d["dev30"] <= 8)]
    d = d[(d["vol_ratio"] <= 0.9) & (d["c"] > d["lo30"])]
    # 止跌确认：当日不能继续大阴线，收盘要在上半区或收红
    d = d[(d["pct"] >= -5) & ((d["pct"] > 0) | (d["close_pos"] >= 0.30))]
    d["score"] = d["dd_hi20"] * 0.5 - d["vol_ratio"] * 20 + d["zt10"] * 3
    return d.sort_values("score", ascending=False)


def pick_F_v1(df, con=None, date="", strong=False):
    """F 二波启动：小连板后快速回落平台上方、缩量止跌、重新放量上冲"""
    d = df.copy()
    d = d[d["lbc_max12"].between(2, 4)]
    d = d[(d["dd_hi20"].between(6, 25)) & (d["vol_ratio"].between(0.5, 1.6))]
    d = d[(d["pct"] >= 3) | (d["dev20"] >= -3)]
    d["score"] = d["lbc_max12"] * 10 + d["pct"] * 2 - d["dd_hi20"] * 0.3
    return d.sort_values("score", ascending=False)


def pick_D(df):
    """弧形爬坡：趋势多头 + 小幅回踩 + 缩量"""
    d = df[(df["ma5"] > df["ma10"]) & (df["ma10"] > df["ma20"])].copy()
    d = d[(d["ret60"] >= 25) & (d["dd_hi20"].between(2, 12)) & (d["vol_ratio"] <= 0.9)]
    d["score"] = d["ret60"] / 10 - d["dd_hi20"] - d["vol_ratio"] * 10
    return d.sort_values("score", ascending=False)


def render(date, results):
    lines = [f"# 每日分类扫描 {date}", ""]
    titles = {"A": "连板接力（多场景）", "B": "二次起爆（涨停密度+浅回撤）",
              "C": "起爆前期（放量突破）", "D": "弧形爬坡（二波）",
              "E": "超跌反弹（20cm 深回撤止跌）", "F": "二波启动（平台缩量再放量）",
              "G": "趋势加速（慢牛+末端加速）",
              "H": "趋势套利-1（机构三角形）", "I": "连阳慢涨（老庄痕迹）"}
    for k, df in results.items():
        lines.append(f"## {k} {titles[k]}（{len(df)} 只）")
        if df.empty:
            lines += ["- 无符合条件标的", ""]
            continue
        show = df.head(8)[["code", "name", "c", "pct", "zt10", "vol_ratio", "range20",
                           "dev20", "板块_涨停数", "score"]].copy()
        show["code"] = show["code"].str[2:]
        show = show.round(2).rename(columns={"c": "现价", "pct": "涨幅", "vol_ratio": "量比",
                                             "range20": "20振幅", "dev20": "距MA20",
                                             "板块_涨停数": "板块涨停", "score": "评分"})
        lines.append(show.to_markdown(index=False))
        for _, r in df.head(6).iterrows():
            cond = ("10cm: 高开≤4%可接，低开>8%放弃" if not str(r["code"]).startswith(("sz30", "sh68"))
                    else "20cm: 高开≤8%可接，低开>8%放弃")
            lines.append(f"- **{r['name']}**：{cond}；止损-4%，冲高回落4%止盈")
        lines.append("")
    return "\n".join(lines)


def record_signals(con, date, results):
    rows = []
    for k, df in results.items():
        for _, r in df.head(6).iterrows():
            is20 = str(r["code"]).startswith(("sz30", "sh68"))
            cond = {"gap_max": 0.08 if is20 else 0.04, "gap_min": -0.08,
                    "note": f"{'20cm' if is20 else '10cm'} 高开≤{8 if is20 else 4}%可接，低开>8%放弃"}
            rows.append({"id": f"{date.replace('-','')}_{r['code']}_{k}", "signal_date": date,
                         "code": r["code"], "name": r["name"], "strategy": f"{k}_scan",
                         "score": float(r["score"]), "entry_cond": json.dumps(cond, ensure_ascii=False),
                         "reason": f"{k}类：zt10={int(r['zt10'])} 量比={r['vol_ratio']} "
                                   f"振幅={r['range20']}% 板块涨停={int(r['板块_涨停数'])}",
                         "status": "pending", "created_at": datetime.now()})
    if rows:
        store.upsert(con, "signals", pd.DataFrame(rows), ["id"])
    print(f"已记录 {len(rows)} 条信号")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--no-record", action="store_true")
    a = ap.parse_args()
    con = store.connect()
    store.init_schema(con)
    date = a.date or con.execute("SELECT max(date) FROM bar_daily").fetchall()[0][0].strftime("%Y-%m-%d")
    df = cat_metrics(con, date)
    sent = sentiment(con, date)
    print(f"{date} 情绪 {'强势' if sent.get('strong') else '弱势'} {sent}")
    print(f"{date} 候选池 {len(df)} 只（可交易，已排除ST/极低活跃）")
    results = {
        "A": pick_A(df),
        "B": pick_B(df, bool(sent.get("strong"))),
        "C": pick_C(df),
        "D": pick_D(df),
        "E": pick_E(df),
        "F": pick_F(df),
        "G": pick_G(df),
        "H": pick_H(df),
        "I": pick_I(df),
    }
    pen = seat_penalty(con, date)
    if pen:
        results = {k: apply_seat_penalty(v, pen) for k, v in results.items()}
        print(f"  砸盘王在榜 {len(pen)} 只 → 已扣 8 分")
    for k, v in results.items():
        print(f"  {k}类 {len(v)} 只")
    md = render(date, results)
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "outputs", f"scan_{date.replace('-', '')}.md")
    open(out, "w", encoding="utf-8").write(md)
    print(md)
    print("已写入", out)
    if not a.no_record:
        record_signals(con, date, results)
    con.close()


if __name__ == "__main__":
    main()
