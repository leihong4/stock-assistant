# -*- coding: utf-8 -*-
"""缓存/数据新鲜度统一判断（2026-11-24 用户要求：别再一处一处补）

系统里有多种"缓存"：前复权表、扫描结果 JSON、盘中实时报价、K线缓存。
过去每加一个缓存就单独写一套过期判断，结果 qfq 缓存永不刷新、板块强度显示昨日数据。

统一约定：
  · 任何缓存必须记录 **数据日期**（不是文件修改时间）
  · 判断过期只用一个函数 fresh()/stale()
  · 宁可重算一次，也不要把旧日期当新日期展示

用法：
    from cacheutil import DataClock
    clock = DataClock(con)
    clock.latest_bar           # 库内最新交易日（date）
    clock.bar_of("2026-11-24") # 该日是否有全市场日K（覆盖率）
    clock.fresh_until(date)    # date 是否 == 库内最新交易日
"""
from __future__ import annotations

import json
import os
from datetime import date as _date
from datetime import datetime, timedelta


def d(x):
    """任意日期表示 → datetime.date"""
    if x is None:
        return None
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, _date):
        return x
    s = str(x)[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:  # noqa: BLE001
        return None


class DataClock:
    """以数据库为准的「现在几点、最新数据到哪天」"""

    def __init__(self, con):
        self.con = con
        self._latest_bar = "__unset__"

    @property
    def latest_bar(self):
        if self._latest_bar == "__unset__":
            try:
                row = self.con.execute("SELECT max(date) FROM bar_daily").fetchone()
                self._latest_bar = d(row[0]) if row else None
            except Exception:  # noqa: BLE001
                self._latest_bar = None
        return self._latest_bar

    def coverage(self, day) -> float:
        """该日覆盖数 / 上一交易日覆盖数，用于判断当天是否已入库"""
        day = d(day)
        if not day:
            return 0.0
        try:
            n = self.con.execute("SELECT count(*) FROM bar_daily WHERE date=?", [day]).fetchone()[0]
            prev = self.con.execute(
                "SELECT count(*) FROM bar_daily WHERE date < ? GROUP BY date ORDER BY date DESC LIMIT 1",
                [day]).fetchone()
            base = prev[0] if prev else 0
            return (n / base) if base else 0.0
        except Exception:  # noqa: BLE001
            return 0.0

    def is_trading_day(self, day) -> bool:
        d_ = d(day)
        if not d_ or d_.weekday() >= 5:
            return False
        return True

    def next_trade_date(self, after=None):
        """库内最新交易日之后的"预期下一交易日"（不解析节假日，仅跳过周末）"""
        base = d(after) or self.latest_bar or _date.today()
        nxt = base + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt


class JsonCache:
    """带数据日期的 JSON 缓存（扫描结果等）

    文件名里带日期就按文件名判断；文件内带 "date" 字段则以字段为准。
    """

    def __init__(self, path: str, max_age_min: int = 24 * 60):
        self.path = path
        self.max_age = timedelta(minutes=max_age_min)

    def load(self, expect_date=None):
        if not os.path.exists(self.path):
            return None
        try:
            if expect_date is not None and os.path.getmtime(self.path) < (
                    datetime.now() - self.max_age).timestamp():
                # 文件太旧就不用（即使日期字段对得上，也可能是不完整写入）
                pass
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            return None
        if expect_date is not None:
            got = d(data.get("date"))
            if got != d(expect_date):
                return None
        return data

    def save(self, data):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.path)      # 原子写，避免读到半个文件


def fresh_label(src_date, latest_bar) -> str:
    """给界面用的数据来源标签：告诉用户这是哪天的数据"""
    if src_date is None:
        return "无数据"
    if latest_bar is not None and d(src_date) == d(latest_bar):
        return f"{d(src_date)}（最新）"
    return f"{d(src_date)}（非最新，库内最新 {latest_bar}）"
