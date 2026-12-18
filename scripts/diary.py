# -*- coding: utf-8 -*-
"""复盘日记：把用户的口述变成「可核对的结构化记录」

为什么要有它（2026-11-30 用户提出）：
  「我能不能每天把复盘经验喂给你，让你去理解我的话、认知这个市场和我的逻辑，
    然后对我的逻辑进行修正和调整，用这个逻辑去改良选股策略和规则？」
  —— 能。但**只存文本没用**：文本三个月后就是一堆话，没法检验。
  所以每条复盘必须落成可核对的三元组：`场合 · 他认定的龙头 · 依据`，
  再由脚本补上「当日数据 / 系统判的场合 / 系统的名次 / T+1 结果」。
  人和系统的**分歧**才是最值钱的训练数据——分歧说明规则错了，或者他的口径需要细化。

存储：memory/diary.jsonl（一行一条，只追加不改写）

用法：
  python scripts/diary.py add --date 2026-11-30 --regime R3 --theme 机器人 \
      --leaders "润和软件,雷迪克,凡拓数创" --note "机器人高潮；常山北明一字=没人卖"
  python scripts/diary.py check      # 核对全部，输出对照表 + 分歧清单
  python scripts/diary.py list
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import regime as RG  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = os.path.join(ROOT, "memory", "diary.jsonl")


def _resolve(con, names: list[str]) -> list[dict]:
    out = []
    for n in names:
        n = n.strip()
        if not n:
            continue
        row = con.execute(
            "SELECT code, name FROM stk_meta WHERE code = ? OR name = ? LIMIT 1", [n, n]).fetchone()
        if row is None:
            row = con.execute(
                "SELECT code, name FROM stk_meta WHERE name LIKE ? LIMIT 1", [f"%{n}%"]).fetchone()
        out.append({"input": n, "code": row[0] if row else None,
                    "name": row[1] if row else None})
    return out


def cmd_add(a):
    con = RG.connect_ro()
    try:
        leaders = _resolve(con, (a.leaders or "").split(","))
    finally:
        con.close()
    rec = {"date": a.date, "regime": a.regime, "theme": a.theme,
           "leaders": leaders, "note": a.note, "system_regime": None}
    os.makedirs(os.path.dirname(P), exist_ok=True)
    with open(P, "a", encoding="utf-8", newline="") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    miss = [x["input"] for x in leaders if not x["code"]]
    print(f"已记 {a.date}，{len(leaders)} 只龙头" + (f"；认不出：{miss}" if miss else ""))
    return 0


def _load() -> list[dict]:
    if not os.path.exists(P):
        return []
    out = []
    with open(P, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def _day_frame(con, d):
    """当日行情：日K优先，盘中退实时快照（否则当天核对全是「无日K」）"""
    df = con.execute("""
        SELECT b.code, m.name, b.pct, b.amount, b.turnover,
               coalesce(z.is_yizi,FALSE) yz, coalesce(z.lbc,0) lbc,
               coalesce(z.is_zt,FALSE) zt
        FROM bar_daily b JOIN stk_meta m ON m.code=b.code
        LEFT JOIN zt_derived z ON z.code=b.code AND z.date=b.date
        WHERE b.date = ?
    """, [d]).df()
    if not df.empty:
        return df.set_index("code"), "日K"
    df = con.execute("""
        SELECT q.code, m.name, q.pct, q.amount, NULL AS turnover,
               FALSE AS yz, 0 AS lbc,
               (q.pct >= CASE WHEN substr(q.code,1,2) = 'bj' THEN 30
                              WHEN substr(q.code,3,2) IN ('30','68') THEN 20 ELSE 10 END - 0.3) AS zt
        FROM live_quote q LEFT JOIN stk_meta m ON m.code = q.code
        WHERE q.date = ?
    """, [d]).df()
    return df.set_index("code"), "实时"


def cmd_check(a):
    recs = _load()
    if a.date:
        recs = [r for r in recs if r["date"] == a.date]
    if not recs:
        print("没有日记记录")
        return 0
    con = RG.connect_ro()
    try:
        rows = []
        for r in recs:
            d = r["date"]
            reg = RG.get_regime(con, d)
            r["system_regime"] = f"{reg['code']}"
            day, src = _day_frame(con, d)
            for L in r["leaders"]:
                c = L["code"]
                if c is None or c not in day.index:
                    rows.append({"日期": d, "他判场合": r["regime"], "系统场合": r["system_regime"],
                                 "龙头": L["input"], "结果": "未识别/无日K"})
                    continue
                x = day.loc[c]
                fut = con.execute("""
                    SELECT date, pct FROM bar_daily WHERE code=? AND date>? ORDER BY date LIMIT 3
                """, [c, d]).df()
                t1 = f"{fut['pct'].iloc[0]:+.1f}%" if len(fut) else "—"
                rows.append({
                    "日期": d, "他判场合": r["regime"], "系统场合": r["system_regime"],
                    "龙头": x["name"], "涨幅": f"{x['pct']:+.1f}%",
                    "状态": "一字" if x["yz"] else ("涨停" if x["zt"] else ""),
                    "连板": int(x["lbc"]), "成交亿": round(x["amount"] / 1e8, 2),
                    "T+1": t1,
                })
    finally:
        con.close()

    df = pd.DataFrame(rows)
    print(df.to_string(index=False))
    dis = [r for r in recs if r["system_regime"] and r["regime"]
           and r["regime"][:2] != r["system_regime"]]
    if dis:
        print("\n分歧（他的场合判断 vs 系统）：")
        for r in dis:
            print(f"  {r['date']} 他={r['regime']} 系统={r['system_regime']} :: {r['note'][:60]}")
    return 0


def cmd_list(a):
    for r in _load():
        names = "/".join(x["name"] or x["input"] for x in r["leaders"])
        print(f"{r['date']} {r['regime']} {r.get('theme') or '':8s} {names}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("add")
    p1.add_argument("--date", required=True)
    p1.add_argument("--regime", default="")
    p1.add_argument("--theme", default="")
    p1.add_argument("--leaders", default="")
    p1.add_argument("--note", default="")
    p1.set_defaults(func=cmd_add)
    p2 = sub.add_parser("check")
    p2.add_argument("--date", default="")
    p2.set_defaults(func=cmd_check)
    p3 = sub.add_parser("list")
    p3.set_defaults(func=cmd_list)
    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
