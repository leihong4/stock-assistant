# -*- coding: utf-8 -*-
"""全市场盘中补扫：不靠日K入库，直接用「腾讯批量快照 + 本地历史」算模式

为什么要它：scan.py 依赖 bar_daily 当日数据，而当日 K 线要收盘后才有。
盘中要发现「不在模式表里的新机会」，只能用快照字段 + 昨日以前的历史算特征。

只用两条最适配盘中的模式：
    C 起爆前期：当日放量拉升、前期不热、位置适中
    G 趋势加速：慢牛多头、贴高或回踩后再加速、不依赖涨停

用法：
    python intraday_scan.py              # 扫一遍，打印命中
    python intraday_scan.py --limit 300  # 只扫前 300 只（自测）
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed   # noqa: E402
import store  # noqa: E402


def hist_features(con) -> pd.DataFrame:
    """每只票截至昨日的历史特征（向量化版，2026-11-25 重写）

    原实现用了 11 次 groupby.apply(lambda ...)，每次都要构造中间 Series，
    引擎每 30 分钟跑一次全市场补扫，内存会一路涨到 300MB+。
    改为 groupby.tail(n) + 聚合，窗口从 120 天收到 90 天（只需 61 根算 60 日涨幅）。
    """
    df = con.execute("""
        SELECT b.code, b.date, b.close, b.high, b.low, b.pct, b.amount,
               coalesce(z.is_zt, FALSE) AS is_zt
        FROM bar_daily b
        LEFT JOIN zt_derived z ON b.code = z.code AND b.date = z.date
        WHERE b.date >= (SELECT max(date) FROM bar_daily) - INTERVAL 90 DAY
    """).df()
    if df.empty:
        return pd.DataFrame()
    df = df.sort_values(["code", "date"], kind="mergesort")
    g = df.groupby("code", sort=False)

    def tail_mean(col, n):
        return df.groupby("code", sort=False).tail(n).groupby("code", sort=False)[col].mean()

    def tail_max(col, n):
        return df.groupby("code", sort=False).tail(n).groupby("code", sort=False)[col].max()

    def tail_min(col, n):
        return df.groupby("code", sort=False).tail(n).groupby("code", sort=False)[col].min()

    out = pd.DataFrame({
        "ma5": tail_mean("close", 5),
        "ma10": tail_mean("close", 10),
        "ma20": tail_mean("close", 20),
        "ma30": tail_mean("close", 30),
        "hi20": tail_max("high", 20),
        "lo20": tail_min("low", 20),
        "zt10": df.groupby("code", sort=False).tail(10).groupby("code", sort=False)["is_zt"].sum().astype(int),
        "vol_std": tail_mean("pct", 60) * 0,      # 占位，下面用 std 覆盖
        "amt20": tail_mean("amount", 20),
        "c_prev": g["close"].last(),
        "c60": df.groupby("code", sort=False).tail(61).groupby("code", sort=False)["close"].first(),
    })
    out["vol_std"] = df.groupby("code", sort=False).tail(60).groupby("code", sort=False)["pct"].std()
    # 近 20 日成交额列表，用于算「今日成交额在全市场/自身历史的分位」
    out["amt_hist"] = df.groupby("code", sort=False).tail(20).groupby("code", sort=False)["amount"].apply(
        lambda x: x.to_numpy())
    return out.reset_index()


def full_scan(con, limit: int = 0):
    hist = hist_features(con)
    if hist.empty:
        return hist, pd.DataFrame()
    codes = hist["code"].tolist()
    if limit:
        codes = codes[:limit]
    q = feed.quote(codes)
    if q.empty:
        return pd.DataFrame(), pd.DataFrame()
    q = q.rename(columns={"代码": "code"})
    for c in ("现价", "涨跌幅", "最高", "最低", "今开", "量比", "成交额万", "换手率"):
        q[c] = pd.to_numeric(q[c], errors="coerce")
    d = q.merge(hist, on="code", how="left")
    d = d[(d["现价"] > 0) & d["ma20"].notna()].copy()
    d["hi20_t"] = np.fmax(d["hi20"], d["最高"])          # 含今日在内的 20 日高
    d["range20"] = (d["hi20_t"] / d["lo20"] - 1) * 100
    d["dev20"] = (d["现价"] / d["ma20"] - 1) * 100
    d["dev30"] = (d["现价"] / d["ma30"] - 1) * 100
    d["dd_hi20"] = (d["hi20_t"] / d["现价"] - 1) * 100
    d["ret60"] = (d["现价"] / d["c60"] - 1) * 100
    d["smooth"] = d["ret60"] / d["vol_std"].clip(lower=0.5)
    d["amt"] = d["成交额万"] * 1e4
    # 2026-11-27 修：hist_features 里 amt_hist 是 x.to_numpy()，元素是 ndarray 不是 list，
    # 原来只判 isinstance(v, list) 恒为 False → amt_pct 全为 0 → C 类「amt_pct>=0.2」恒不成立，
    # 盘中补扫的 C 类从上线起命中数一直是 0（今天润和软件/软通动力这类算力股就是这么漏的）。
    d["amt_pct"] = [float(np.mean(np.asarray(v) < a))
                    if isinstance(v, (list, np.ndarray)) and len(v) else 0.0
                    for v, a in zip(d["amt_hist"], d["amt"])]
    d = d.rename(columns={"现价": "c", "涨跌幅": "pct", "量比": "vol_ratio"})

    # —— C 起爆前期（2026-11-27 与收盘扫描 pick_C_v3 对齐口径）——
    from scan import vol_quality, turnover_quality   # 量能趋势 + 换手率天量口径
    c = d[(d["pct"] >= 4) & (d["vol_ratio"] >= 1.0) & (d["zt10"] <= 1)
          & (d["range20"] <= 40) & (d["dev20"] >= -8) & (d["amt_pct"] >= 0.1)].copy()
    c["mode"] = "C"
    c["score"] = (c["vol_ratio"].map(vol_quality) * 4 + c["pct"] + c["amt_pct"] * 10
                  + (c["换手率"].map(turnover_quality) if "换手率" in c.columns else 0.0))

    # —— G 趋势加速（G1 贴高 / G2 回踩再加速）——
    base = d[(d["c"] > d["ma20"]) & (d["ma20"] > d["ma30"])
             & (d["ret60"] >= 25) & (d["ret60"] <= 250)
             & (d["vol_ratio"].between(0.8, 3.0)) & (d["smooth"] >= 3)].copy()
    g1 = (base["dd_hi20"] <= 8) & base["pct"].between(2, 10.5) & (base["zt10"] <= 1)
    g2 = base["dd_hi20"].between(8, 25) & (base["dev30"] >= -2) & (base["pct"] >= 5) & (base["zt10"] <= 2)
    g = base[g1 | g2].copy()
    g["mode"] = "G"
    g["score"] = (g["smooth"].clip(0, 40) * 0.8 + (8 - g["dd_hi20"].clip(0, 8)) * 2
                  + g["vol_ratio"].clip(0, 3) * 4 + g["pct"])

    res = pd.concat([c, g], ignore_index=True) if not (c.empty and g.empty) else pd.DataFrame()

    # —— A 连板接力（2026-11-30 新增：盘中补 A 类，用户要求）——
    # 盘中拿不到封单/首封时间（东财池子只有收盘后有），所以只用：
    #   昨日 zt_derived 的 lbc + 1（今日涨停即连板）、所属行业的今日涨停家数/最高板。
    # 不做题材维度（盘中 ths_reason 常常还没抓），题材留给收盘扫描的 S5。
    try:
        meta = con.execute("""
            SELECT m.code, coalesce(m.industry, '') AS ind,
                   coalesce(z.lbc, 0) AS prev_lbc
            FROM stk_meta m
            LEFT JOIN zt_derived z ON z.code = m.code
                 AND z.date = (SELECT max(date) FROM zt_derived)
        """).df()
        a = d.merge(meta, on="code", how="left")
        # 没有行业数据的票不能都塞进同一个桶（否则会算出「某行业 90 家涨停」的假热度）
        blank = a["ind"].fillna("") == ""
        a.loc[blank, "ind"] = a.loc[blank, "code"]
        r = a["code"].map(lambda x: 0.30 if x.startswith("bj")
                          else (0.20 if x[2:4] in ("30", "68") else 0.10))
        lp = np.floor(a["c_prev"] * (1 + r) * 100 + 0.5) / 100
        a["lbc_t"] = np.where(a["c"] >= lp - 0.005, a["prev_lbc"].fillna(0) + 1, 0)
        zt = a[a["lbc_t"] >= 1]
        if not zt.empty:
            grp = zt.groupby("ind")["lbc_t"]
            a["ind_zt"] = a["ind"].map(grp.size()).fillna(0)
            a["ind_top"] = a["ind"].map(grp.max()).fillna(0)
            aa = a[a["lbc_t"] >= 1].copy()
            aa["mode"] = "A"
            lead = (aa["lbc_t"] >= aa["ind_top"]).astype(int)
            aa["score"] = (aa["lbc_t"].clip(0, 6) * 8
                           + aa["ind_zt"].clip(0, 12) * 2
                           + lead * 10)
            res = pd.concat([res, aa], ignore_index=True) if not res.empty else aa
    except Exception as e:  # noqa: BLE001
        print(f"  A 类盘中补扫失败 {type(e).__name__}: {str(e)[:60]}", flush=True)

    if not res.empty:
        res = res.sort_values("score", ascending=False).drop_duplicates("code")
    return res, d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--top", type=int, default=12)
    a = ap.parse_args()
    con = store.connect()
    try:
        df, _ = full_scan(con, a.limit)
    finally:
        con.close()
    if df.empty:
        print("无命中")
        return 0
    cols = ["code", "名称", "mode", "c", "pct", "vol_ratio", "ret60", "dd_hi20", "dev20", "score"]
    print(f"盘中补扫命中 {len(df)} 只（各模式 Top{a.top}）")
    for m in ("G", "C"):
        sub = df[df["mode"] == m].head(a.top)
        if len(sub):
            print(f"\n[{m}]")
            print(sub[cols].round(2).to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
