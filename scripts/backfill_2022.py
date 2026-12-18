# -*- coding: utf-8 -*-
"""把日线历史补到 2022-01（用户要求：疫情后资金信息开始表露）"""
import sys
import time
import pandas as pd
import store
import feed

con = store.connect()
store.init_schema(con)
codes = con.execute("SELECT DISTINCT code FROM bar_daily").df()["code"].tolist()
print(f"标的 {len(codes)}", flush=True)

# 已覆盖检查：2023-06 前有数据的视为第一段已完成
done = con.execute("SELECT DISTINCT code FROM bar_daily WHERE date < '2023-06-01'").df()["code"].tolist()
done = set(done)
todo = [c for c in codes if c not in done]
print(f"已覆盖 2023 前 {len(done)}，待抓 {len(todo)}", flush=True)

LEGACY = "https://ifzq.gtimg.cn/appstock/app/kline/kline?param={c},day,{d1},{d2},640"
rows, fail, t0 = [], 0, time.time()
for i, c in enumerate(todo, 1):
    try:
        for d1, d2 in [("2022-01-01", "2023-12-31"), ("2023-12-01", "2025-08-10")]:
            url = LEGACY.format(c=c, d1=d1, d2=d2)
            js = feed._with_retry(lambda u=url: feed._web.get(u, timeout=12)).json()
            node = js.get("data", {}).get(c, {})
            data = node.get("day") or []
            for it in data:
                if len(it) < 6:
                    continue
                rows.append({"code": c, "date": it[0], "open": float(it[1]), "close": float(it[2]),
                             "high": float(it[3]), "low": float(it[4]), "volume": float(it[5])})
            time.sleep(0.03)
    except Exception:
        fail += 1

    if i % 25 == 0 and rows:
        df = pd.DataFrame(rows).drop_duplicates(["code", "date"])
        df["date"] = pd.to_datetime(df["date"]).dt.date
        df["pct"] = df.groupby("code")["close"].pct_change() * 100
        df["source"] = "tx_unadj"
        df["amount"] = None
        df["turnover"] = None
        df["float_mv"] = None
        df["adj_factor"] = 1.0
        store.upsert(con, "bar_daily", df, ["code", "date"])
        rows = []
        eta = (len(todo) - i) / max(i / (time.time() - t0), 0.01) / 60
        print(f"  {i}/{len(todo)} 失败{fail} ETA {eta:.0f}分钟", flush=True)

if rows:
    df = pd.DataFrame(rows).drop_duplicates(["code", "date"])
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["pct"] = df.groupby("code")["close"].pct_change() * 100
    df["source"] = "tx_unadj"
    df["amount"] = None
    df["turnover"] = None
    df["float_mv"] = None
    df["adj_factor"] = 1.0
    store.upsert(con, "bar_daily", df, ["code", "date"])

print(f"完成：失败 {fail}，用时 {(time.time()-t0)/60:.0f} 分钟", flush=True)
r = con.execute("SELECT min(date), max(date), count(*) FROM bar_daily").df()
print(r.to_string(index=False))
con.close()
