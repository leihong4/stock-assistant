# -*- coding: utf-8 -*-
"""持仓跟踪：add / list / close"""
from __future__ import annotations

import argparse
import sys
import os

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402
import feed   # noqa: E402


def add(code, date, price, shares=0, note=""):
    con = store.connect()
    store.init_schema(con)
    code = feed.norm(code)
    name = con.execute("SELECT name FROM stk_meta WHERE code=?", [code]).fetchall()
    name = name[0][0] if name else code
    row = {"id": f"{date.replace('-','')}_{code}", "code": code, "name": name,
           "open_date": date, "open_price": price, "shares": shares,
           "stop_price": round(price * 0.96, 2), "target_price": round(price * 1.04, 2),
           "note": note, "status": "open", "closed_date": None,
           "close_price": None, "pnl_pct": None}
    store.upsert(con, "positions", pd.DataFrame([row]), ["id"])
    print(f"已记录持仓：{name} {code} 成本 {price} 止损 {row['stop_price']} 目标 {row['target_price']}")
    con.close()


def list_pos():
    con = store.connect(read_only=True)
    df = con.execute("SELECT * FROM positions WHERE status='open' ORDER BY open_date DESC").df()
    if df.empty:
        print("无持仓"); con.close(); return
    q = feed.quote(df["code"].tolist())
    q = q.set_index("代码")
    for _, r in df.iterrows():
        cur = q.loc[r["code"], "现价"] if r["code"] in q.index else None
        if cur is None:
            print(f"{r['name']} {r['code']} 成本{r['open_price']} 无行情"); continue
        pnl = (cur / r["open_price"] - 1) * 100
        flag = "🔴止损" if cur <= r["stop_price"] else ("✅达目标" if cur >= r["target_price"] else "")
        print(f"{r['name']} {r['code']} 成本{r['open_price']} 现价{cur} 浮盈{pnl:+.2f}% "
              f"止损{r['stop_price']} 目标{r['target_price']} {flag}")
    con.close()


def close(code, price, date=""):
    con = store.connect()
    code = feed.norm(code)
    row = con.execute("SELECT * FROM positions WHERE code=? AND status='open'", [code]).df()
    if row.empty:
        print("无此持仓"); con.close(); return
    r = row.iloc[0]
    pnl = (price / r["open_price"] - 1) * 100
    con.execute("""UPDATE positions SET status='closed', closed_date=?, close_price=?, pnl_pct=?
                   WHERE id=?""", [date or str(pd.Timestamp.now().date()), price, round(pnl, 2), r["id"]])
    print(f"已平仓 {r['name']} 盈亏 {pnl:+.2f}%")
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    a = sub.add_parser("add"); a.add_argument("--code", required=True); a.add_argument("--date", required=True)
    a.add_argument("--price", type=float, required=True); a.add_argument("--shares", type=int, default=0)
    a.add_argument("--note", default="")
    b = sub.add_parser("list")
    c = sub.add_parser("close"); c.add_argument("--code", required=True); c.add_argument("--price", type=float, required=True)
    args = ap.parse_args()
    if args.cmd == "add":
        add(args.code, args.date, args.price, args.shares, args.note)
    elif args.cmd == "close":
        close(args.code, args.price)
    else:
        list_pos()
