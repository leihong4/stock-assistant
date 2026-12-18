# -*- coding: utf-8 -*-
"""
次日回顾 / 反馈闭环
流程：盘后记录建议(含开仓条件) → T+1 判定是否触发 → 跟踪 T+1~T+5 → 统计归因 → 按规则调整

用法：
    python review.py record --date 2026-11-20            # 把当日候选池前N只写入
    python review.py update                              # 更新所有待跟踪信号
    python review.py stats                               # 按策略/条件统计
    python review.py policy                              # 输出是否该调整规则
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

# ---- 规则调整政策（用户要求：决定调整周期与幅度，用回测判断）
POLICY = {
    "min_samples": 8,        # 单个规则至少 8 条样本才考虑调整
    "review_cycle_days": 5,  # 每 5 个交易日一个调整周期
    "review_cycle_signals": 10,  # 或累计 10 条信号，先到为准
    "win_rate_floor": 0.40,  # 周期内命中率低于 40% 才触发调整
    "max_param_change": 0.20,  # 单次参数调整不超过 20%
    "one_rule_per_cycle": True,  # 每周期只调一条规则
    "require_backtest": True,    # 调整前必须用历史数据回测（样本≥200）
}


def _id(date: str, code: str) -> str:
    return f"{date.replace('-', '')}_{code}"


def record(date: str, top: int = 10, strategy: str = "candidates_v1"):
    con = store.connect()
    store.init_schema(con)
    import candidates as C
    raw = C.load_day(con, date) if hasattr(C, "load_day") else None
    df, _ = C.enrich(con, raw, date, 500, False)
    df = df.head(top)
    rows = []
    for _, r in df.iterrows():
        is_20 = str(r["code"]).startswith(("sz30", "sh68"))
        cond = {"gap_max": 0.08 if is_20 else 0.04, "gap_min": -0.08,
                "note": ("20cm: 高开≤8%可接、低开>8%放弃" if is_20
                         else "10cm: 高开≤4%可接、低开>8%放弃")}
        rows.append({
            "id": _id(date, r["code"]), "signal_date": date, "code": r["code"],
            "name": r["name"], "strategy": strategy, "score": float(r["得分"]),
            "entry_cond": json.dumps(cond, ensure_ascii=False),
            "reason": str(r["买点"]), "status": "pending",
            "created_at": datetime.now(),
        })
    store.upsert(con, "signals", pd.DataFrame(rows), ["id"])
    print(f"已记录 {len(rows)} 条信号（{date}，策略 {strategy}）")
    con.close()


def update():
    con = store.connect()
    store.init_schema(con)
    sig = con.execute("SELECT * FROM signals WHERE status != 'closed'").df()
    if sig.empty:
        print("没有待跟踪信号"); con.close(); return
    rows = []
    close_ids = []
    for _, s in sig.iterrows():
        code, d0 = s["code"], s["signal_date"]
        bars = con.execute("""
            SELECT date, open, high, low, close FROM bar_daily
            WHERE code = ? AND date >= ? ORDER BY date LIMIT 6
        """, [code, str(d0)]).df()
        if len(bars) < 2:
            continue
        bars = bars.iloc[1:]  # T+1 起
        t1 = bars.iloc[0]
        prev_close = con.execute("""
            SELECT close FROM bar_daily WHERE code=? AND date < ? ORDER BY date DESC LIMIT 1
        """, [code, str(bars.iloc[0]["date"])]).fetchall()
        prev_close = prev_close[0][0] if prev_close else np.nan
        gap = (t1["open"] / prev_close - 1) if prev_close else np.nan
        cond = json.loads(s["entry_cond"])
        triggered = bool(gap is not None and not pd.isna(gap)
                         and cond["gap_min"] <= gap <= cond["gap_max"])
        entry = t1["open"] if triggered else np.nan
        rets = {}
        for n in (1, 3, 5):
            if len(bars) > n - 1:
                b = bars.iloc[n - 1]
                rets[f"ret{n}"] = (b["close"] / entry - 1) * 100 if triggered else np.nan
            else:
                rets[f"ret{n}"] = np.nan
        max_up = (bars["high"].max() / entry - 1) * 100 if triggered else np.nan
        max_dd = (bars["low"].min() / entry - 1) * 100 if triggered else np.nan
        zt_hit = bool((bars["close"] / bars["close"].shift(1) - 1).max() > 0.095) if len(bars) > 1 else False
        # 先触判定：按日序逐日检查，同日双触按「止损优先」（保守）
        verdict = "未触发"
        if triggered:
            verdict = "持有"
            tp_px, sl_px = entry * 1.04, entry * 0.96
            for _, b in bars.iterrows():
                if b["low"] <= sl_px:
                    verdict = "止损"; break
                if b["high"] >= tp_px:
                    verdict = "止盈"; break
        if verdict in ("止盈", "止损") or len(bars) >= 5:
            close_ids.append(s["id"])
        rows.append({
            "id": s["id"], "check_date": bars.iloc[-1]["date"],
            "gap": round(gap * 100, 2) if not pd.isna(gap) else None,
            "triggered": triggered, "entry_price": round(entry, 2) if triggered else None,
            "ret1": round(rets["ret1"], 2) if triggered else None,
            "ret3": round(rets["ret3"], 2) if triggered else None,
            "ret5": round(rets["ret5"], 2) if triggered else None,
            "max_up": round(max_up, 2) if triggered else None,
            "max_dd": round(max_dd, 2) if triggered else None,
            "zt_hit": zt_hit,
            "stop_hit": verdict == "止损",
            "tp_hit": verdict == "止盈",
            "verdict": verdict,
        })
    if rows:
        store.upsert(con, "signal_review", pd.DataFrame(rows), ["id"])
    # 跟踪只做 5 天：T+5 走完或已止盈/止损就关闭，不再占后续复盘
    if close_ids:
        con.executemany("UPDATE signals SET status='closed' WHERE id=?", [[i] for i in close_ids])
    print(f"更新 {len(rows)} 条，关闭 {len(close_ids)} 条（T+5 到期/已止盈止损）")
    con.close()


def stats():
    con = store.connect(read_only=True)
    df = con.execute("""
        SELECT s.strategy, s.name, s.score, r.gap, r.triggered, r.ret1, r.ret3, r.ret5,
               r.max_up, r.max_dd, r.verdict
        FROM signals s LEFT JOIN signal_review r ON s.id = r.id
    """).df()
    print(f"信号 {len(df)} 条，已触发 {int(df['triggered'].sum()) if 'triggered' in df else 0}")
    if "triggered" in df:
        t = df[df["triggered"] == True]
        if len(t):
            print(f"\n触发样本 {len(t)}：T+3 均值 {t['ret3'].mean():+.2f}%  胜率 "
                  f"{(t['ret3'] > 0).mean()*100:.0f}%  T+5 均值 {t['ret5'].mean():+.2f}%  "
                  f"止盈率 {(t['verdict'] == '止盈').mean()*100:.0f}%  止损率 {(t['verdict'] == '止损').mean()*100:.0f}%")
            print(t.sort_values("ret3", ascending=False).to_string(index=False))
    con.close()


def policy():
    con = store.connect(read_only=True)
    df = con.execute("""
        SELECT count(*) n,
               sum(CASE WHEN r.triggered THEN 1 ELSE 0 END) trig,
               sum(CASE WHEN r.id IS NULL THEN 1 ELSE 0 END) pending,
               avg(r.ret3) r3,
               avg(CASE WHEN r.triggered THEN (r.ret3>0)::INT END) win,
               sum(CASE WHEN r.ret3 IS NOT NULL THEN 1 ELSE 0 END) n3,
               count(DISTINCT s.signal_date) AS n_days
        FROM signals s LEFT JOIN signal_review r ON s.id=r.id
        WHERE NOT (s.status = 'closed' AND r.id IS NULL)   -- 排除作废信号，保留已了结的交易
    """).df().iloc[0]
    print("== 规则调整检查 ==")
    trig = int(df["trig"] or 0)
    pending = int(df["pending"] or 0)
    print(f"信号 {int(df['n'])} 条：已触发 {trig} / 已判定未触发 "
          f"{int(df['n']) - trig - pending} / 待判定 {pending}")
    n3 = int(df["n3"] or 0)
    ok_samples = n3 >= POLICY["min_samples"]
    win = df["win"] or 0
    print(f"T+3 样本 {n3} 条（门槛 {POLICY['min_samples']}）："
          + ("通过" if ok_samples else "不足，不调整"))
    if ok_samples:
        print(f"T+3 均值 {df['r3']:+.2f}%  命中率 {win*100:.0f}% vs 下限 "
              f"{POLICY['win_rate_floor']*100:.0f}% → "
              f"{'需要调整' if win < POLICY['win_rate_floor'] else '维持'}")
    print(f"调整周期：每 {POLICY['review_cycle_days']} 个交易日或 "
          f"{POLICY['review_cycle_signals']} 条信号（先到为准）"
          f" → 当前 {int(df['n_days'])} 个信号日 / {int(df['n'])} 条")
    print(f"单次调整幅度上限 {POLICY['max_param_change']*100:.0f}%，每周期只调一条")
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["record", "update", "stats", "policy"])
    ap.add_argument("--date", default="")
    ap.add_argument("--top", type=int, default=10)
    a = ap.parse_args()
    if a.cmd == "record":
        record(a.date or datetime.now().strftime("%Y-%m-%d"), a.top)
    elif a.cmd == "update":
        update()
    elif a.cmd == "stats":
        stats()
    else:
        policy()
