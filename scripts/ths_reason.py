# -*- coding: utf-8 -*-
"""同花顺 涨停/跌停「异动原因」抓取（零 token，只有 1–3 个请求）

为什么用它：我们要的是**资金认可的原因**，不是概念词。
同花顺给每只涨停/跌停股一条 `reason_type`（如「AI漫剧+剧集发行+北京国资」），
是结合消息面人工/算法整理过的结论，直接省掉自己收集信息的活。

数据源：
    涨停池 https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool
    跌停池 https://data.10jqka.com.cn/dataapi/limit_up/lower_limit_pool

用法：
    python scripts/ths_reason.py                 # 当日（自动取最近交易日）
    python scripts/ths_reason.py --date 2026-11-24
    python scripts/ths_reason.py --show 20       # 打印题材排行

产出：
    · 表 ths_reason(date, code, name, direction, reason, high_days, limit_type, turnover)
    · outputs/ths_reason_YYYYMMDD.md（题材聚合 + 我方候选的原因）
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIELDS = ("199112,10,9001,330323,330324,330325,9002,330329,"
          "133971,133970,1968584,3475914,9003,9004")


def _session():
    from curl_cffi import requests as creq
    s = creq.Session(impersonate="chrome")
    s.headers.update({"Referer": "https://data.10jqka.com.cn/",
                      "User-Agent": "Mozilla/5.0"})
    return s


def fetch_pool(kind: str, date: str) -> list[dict]:
    """kind: up / down。返回原始记录列表"""
    s = _session()
    path = "limit_up_pool" if kind == "up" else "lower_limit_pool"
    url = f"https://data.10jqka.com.cn/dataapi/limit_up/{path}"
    d = date.replace("-", "")
    out, page = [], 1
    while page <= 10:
        params = {"page": page, "limit": 200, "field": FIELDS,
                  "filter": "HS,GEM2STAR", "order_field": "330324",
                  "order_type": "0", "date": d}
        js = {}
        for attempt in range(3):          # DNS/超时偶发，重试 3 次
            try:
                r = s.get(url, params=params, timeout=20)
                js = r.json()
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 2:
                    print(f"  {kind} 第 {page} 页失败 {type(e).__name__}: {str(e)[:60]}")
                else:
                    import time as _t
                    _t.sleep(2 + attempt * 3)
        info = ((js.get("data") or {}).get("info") or [])
        if not info:
            break
        out.extend(info)
        if len(info) < 200:
            break
        page += 1
    return out


def to_rows(records: list[dict], date: str, direction: str) -> list[dict]:
    rows = []
    for r in records:
        code = str(r.get("code") or "")
        if not code:
            continue
        mkt = str(r.get("market_type") or "")
        if mkt == "HS":
            prefix = "sh" if code.startswith(("6", "9")) else ("bj" if code.startswith(("4", "8")) else "sz")
        else:
            prefix = "bj" if code.startswith(("4", "8")) else ("sh" if code.startswith("6") else "sz")
        rows.append({
            "date": date, "code": prefix + code, "name": r.get("name"),
            "direction": direction,
            "reason": (r.get("reason_type") or "").strip() or "未标注",
            "high_days": r.get("high_days") or "",
            "limit_type": r.get("limit_up_type") or r.get("limit_down_type") or "",
            "turnover": r.get("turnover_rate"),
        })
    return rows


def themes_of(rows: list[dict]):
    """按「+」拆原因词，统计哪些原因被多只涨停股共享"""
    cnt, members = Counter(), defaultdict(list)
    for r in rows:
        for t in str(r["reason"]).replace("＋", "+").split("+"):
            t = t.strip()
            if 1 <= len(t) <= 12:
                cnt[t] += 1
                members[t].append(r["name"])
    return cnt, members


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--show", type=int, default=12)
    ap.add_argument("--no-down", action="store_true", help="不抓跌停")
    ap.add_argument("--days", type=int, default=1, help="回补最近 N 个交易日")
    a = ap.parse_args()

    con = store.connect()
    try:
        if a.date:
            dates = [a.date]
        else:
            dates = [str(r[0])[:10] for r in con.execute(
                "SELECT DISTINCT date FROM bar_daily ORDER BY date DESC LIMIT ?",
                [max(1, a.days)]).fetchall()]
        date = dates[0]
        con.execute("""CREATE TABLE IF NOT EXISTS ths_reason (
            date DATE, code VARCHAR, name VARCHAR, direction VARCHAR,
            reason VARCHAR, high_days VARCHAR, limit_type VARCHAR, turnover DOUBLE,
            PRIMARY KEY (date, code, direction))""")

        import pandas as pd
        rows, summary = [], []
        for d_ in dates:
            up = to_rows(fetch_pool("up", d_), d_, "up")
            down = [] if a.no_down else to_rows(fetch_pool("down", d_), d_, "down")
            rows += up + down
            summary.append(f"{d_} 涨停 {len(up)} / 跌停 {len(down)}")
        if rows:
            store.upsert(con, "ths_reason", pd.DataFrame(rows),
                         ["date", "code", "direction"])
        print("；".join(summary) + f"；入库 {len(rows)} 条")

        cnt, members = themes_of(up)
        lines = [f"# 涨停原因（同花顺，{date}）", ""]
        for t, n in cnt.most_common(a.show):
            if n < 2:
                continue
            nm = "、".join(members[t][:6])
            lines.append(f"- **{t}**（{n} 只）：{nm}")

        # 我方当日候选的原因对照
        try:
            my = con.execute("""
                SELECT s.name, s.strategy, t.reason, t.high_days
                FROM signals s LEFT JOIN ths_reason t
                  ON t.code = s.code AND t.date = s.signal_date AND t.direction = 'up'
                WHERE s.signal_date = ? ORDER BY s.strategy, s.score DESC
            """, [date]).df()
            if not my.empty and my["reason"].notna().any():
                lines += ["", "## 我方候选的涨停原因"]
                seen = set()
                for _, r in my.iterrows():
                    if r["name"] in seen or not isinstance(r["reason"], str):
                        continue
                    seen.add(r["name"])
                    lines.append(f"- {r['name']}（{str(r['strategy']).split('_')[0]}）：{r['reason']}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"（候选对照失败：{type(e).__name__}）")

        out = os.path.join(BASE, "outputs", f"ths_reason_{date.replace('-', '')}.md")
        with open(out, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print("\n".join(lines[:14]))
        print(f"\n已写入 {out}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
