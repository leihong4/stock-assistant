# -*- coding: utf-8 -*-
"""评分的唯一来源（2026-11-26 收敛）

背景：`minute_score` 曾被复制到 signal_engine / score_pick / server 三处。
改一处忘另两处 → 盘中排行和收盘定型的口径就会漂移。现在只有这一份。

两个分：
  · minute_score  分时承接分 0-100（只用快照：现价/均价/今开/量比，零额外请求）
  · k_percentile  日K分 = 模式内百分位 0-100（跨模式可比）
综合分 = 0.5×日K百分位 + 0.5×分时承接分，且**只在该模式样本≥3 时给出**。
"""
from __future__ import annotations


def _f(x):
    try:
        v = float(x)
    except Exception:  # noqa: BLE001
        return None
    return None if v != v else v


def minute_score(price, avg, open_p, vol_ratio):
    """分时承接分 0-100

    站上均价 25；对均价溢价 −1%~+3% 30；相对今开 −2%~+4% 25；量比 0.8~2.5 20。
    拿不到均价时分时分为 None（盘前/无数据属于这一类）。
    """
    p, a, o, v = _f(price), _f(avg), _f(open_p), _f(vol_ratio)
    if not p or not a:
        return None
    sc = 25.0 if p >= a else 8.0
    sc += 30 * min(1.0, max(0.0, ((p / a - 1) * 100 + 1) / 4))
    if o:
        sc += 25 * min(1.0, max(0.0, ((p / o - 1) * 100 + 2) / 6))
    if v:
        sc += 20 * min(1.0, max(0.0, (v - 0.8) / 1.7))
    return round(sc, 1)


def k_percentile(scores, value):
    """value 在 scores 里的百分位（0-100）；样本 <3 时返回 None（百分位无意义）"""
    vals = [float(x or 0) for x in scores]
    n = len(vals)
    if n < 3:
        return None
    v = float(value or 0)
    return round(100.0 * sum(1 for x in vals if x <= v) / n, 1)


def combined(kpct, m_score):
    """综合分；两半缺一就用另一半。调用方负责判断「是否到该给的时候」"""
    if kpct is None and m_score is None:
        return None
    if kpct is None:
        return round(float(m_score), 1)
    if m_score is None:
        return round(float(kpct), 1)
    return round(0.5 * float(kpct) + 0.5 * float(m_score), 1)
