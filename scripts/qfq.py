# -*- coding: utf-8 -*-
"""前复权日线（东财）落库 + 查询

2026-11-24 修复：原来只要缓存里有 >50 行就直接返回，导致日K永远停在缓存那天
（补了新数据也不更新）。现在按"缓存末日 vs 本地日K末日"判断是否过期，
过期就重抓，并在内存里把新数据并进去（即使当前连接只读也能画出最新K线）。
"""
import os
import sys

import pandas as pd
from curl_cffi import requests as creq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402
import feed  # noqa: E402


def fetch_qfq(code: str) -> pd.DataFrame:
    c = feed.norm(code)
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
           f"secid={feed.em_secid(c)}&klt=101&fqt=1&beg=19900101&end=20500101"
           "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61")
    r = creq.Session(impersonate="chrome").get(
        url, headers={"Referer": "https://quote.eastmoney.com/"}, timeout=15)
    js = r.json()
    data = (js.get("data") or {}).get("klines") or []
    rows = []
    for s in data:
        p = s.split(",")
        rows.append({"code": c, "date": p[0], "open": float(p[1]), "close": float(p[2]),
                     "high": float(p[3]), "low": float(p[4]), "volume": float(p[5]),
                     "amount": float(p[6]) if len(p) > 6 else None})
    return pd.DataFrame(rows)


def _d(x):
    try:
        return pd.Timestamp(x).date()
    except Exception:  # noqa: BLE001
        return None


def ensure_qfq(con, code: str) -> pd.DataFrame:
    """返回该股前复权日线（升序）。缓存过期时重抓，并尽力写库。"""
    c = feed.norm(code)
    df = con.execute("SELECT * FROM bar_qfq WHERE code=? ORDER BY date", [c]).df()
    if not df.empty:
        df["date"] = pd.to_datetime(df["date"])

    stale = len(df) <= 50
    if not stale:
        try:
            latest = con.execute("SELECT max(date) FROM bar_daily WHERE code=?", [c]).fetchone()[0]
            if latest is not None and _d(df["date"].max()) < _d(latest):
                stale = True
        except Exception:  # noqa: BLE001
            stale = False

    if not stale:
        return df

    try:
        new = fetch_qfq(c)
        if new.empty:
            return df
        new["date"] = pd.to_datetime(new["date"])
        # 尽力落库：App 的连接是只读的，写不进去也不影响本次绘图
        try:
            w = store.connect()
            try:
                store.upsert(w, "bar_qfq", new, ["code", "date"])
            finally:
                w.close()
        except Exception:  # noqa: BLE001
            pass
        if not df.empty:
            df["date"] = pd.to_datetime(df["date"])
            merged = pd.concat([df, new], ignore_index=True)
        else:
            merged = new
        merged = merged.drop_duplicates("date").sort_values("date").reset_index(drop=True)
        return merged
    except Exception as e:  # noqa: BLE001
        print("qfq fetch fail", c, e)
        return df


if __name__ == "__main__":
    con = store.connect()
    store.init_schema(con)
    d = ensure_qfq(con, "sz300390")
    print(len(d), d.tail(3).to_string(index=False))
    con.close()
