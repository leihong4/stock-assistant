# -*- coding: utf-8 -*-
"""
ETL：抓取 → 落库 → 派生特征
用法：
    python etl.py --days 30                 # 全流程（涨停/跌停/炸板/龙虎榜/日K/指数/市场/特征）
    python etl.py --days 30 --only pools    # 只跑池子
    python etl.py --only bars --codes-file data/zt_codes.txt
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import time
from datetime import datetime

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402
import store  # noqa: E402

BASE = feed.BASE
INDEXES = {"sh000001": "上证指数", "sz399001": "深证成指", "sz399006": "创业板指",
           "sh000688": "科创50", "bj899050": "北证50"}


def log(msg: str):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- 池子

def _pool(url_tpl: str, date: str) -> list[dict]:
    js = feed._with_retry(lambda: feed._web.get(url_tpl.format(date=date), timeout=12).json())
    return ((js.get("data") or {}).get("pool") or [])


def fetch_pools(con, dates: list[str]):
    zt_rows, dt_rows, zb_rows = [], [], []
    for d in dates:
        d8 = d.replace("-", "")
        try:
            for p in _pool("https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
                           "&dpt=wz.ztzt&Pageindex=0&pagesize=500&sort=fbt%3Aasc&date={date}", d8):
                zt_rows.append({
                    "date": d, "code": feed.norm(p["c"]), "name": p["n"],
                    "price": p["p"] / 1000, "pct": p["zdp"], "amount": p["amount"],
                    "float_mv": p["ltsz"], "turnover": p["hs"], "lbc": p["lbc"],
                    "fbt": p["fbt"], "lbt": p["lbt"], "fund": p["fund"],
                    "industry": p.get("hybk", ""),
                })
        except Exception as e:  # noqa: BLE001
            log(f"  {d} 涨停池失败 {str(e)[:40]}")
        try:
            for p in _pool("https://push2ex.eastmoney.com/getTopicDTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
                           "&dpt=wz.ztzt&Pageindex=0&pagesize=500&sort=fund%3Aasc&date={date}", d8):
                dt_rows.append({
                    "date": d, "code": feed.norm(p["c"]), "name": p["n"],
                    "price": p["p"] / 1000, "pct": p["zdp"], "amount": p["amount"],
                    "float_mv": p["ltsz"], "turnover": p["hs"],
                    "lbc": p.get("lbc") or 0, "fund": p.get("fund"),
                })
        except Exception as e:  # noqa: BLE001
            log(f"  {d} 跌停池失败 {str(e)[:40]}")
        try:
            for p in _pool("https://push2ex.eastmoney.com/getTopicZBPool?ut=7eea3edcaed734bea9cbfc24409ed989"
                           "&dpt=wz.ztzt&Pageindex=0&pagesize=500&sort=fbt%3Aasc&date={date}", d8):
                zb_rows.append({
                    "date": d, "code": feed.norm(p["c"]), "name": p["n"],
                    "price": p["p"] / 1000, "pct": p["zdp"], "amount": p.get("amount"),
                    "turnover": p.get("hs"), "fbt": p.get("fbt"), "zbc": p.get("zbc"),
                })
        except Exception as e:  # noqa: BLE001
            log(f"  {d} 炸板池失败 {str(e)[:40]}")
        time.sleep(0.25)
    n1 = store.upsert(con, "zt_pool", pd.DataFrame(zt_rows), ["date", "code"])
    n2 = store.upsert(con, "dt_pool", pd.DataFrame(dt_rows), ["date", "code"])
    n3 = store.upsert(con, "zb_pool", pd.DataFrame(zb_rows), ["date", "code"])
    log(f"池子: 涨停 {n1} / 跌停 {n2} / 炸板 {n3}")
    return zt_rows


def fetch_lhb(con, dates: list[str]):
    """已并入 main() 的 lhb 分支（逐日抓取、带日期落库）"""
    raise NotImplementedError("use main()'s lhb branch")


# ---------------------------------------------------------------- 日K / 指数

def fetch_meta(con):
    """代码→名称/市值 基准表，用于交叉校验池子数据（东财池子偶尔 code/name 错配）"""
    codes = con.execute("""
        SELECT code FROM zt_pool UNION SELECT code FROM dt_pool
        UNION SELECT code FROM zb_pool UNION SELECT code FROM lhb
    """).df()["code"].tolist()
    rows = []
    for i in range(0, len(codes), 60):
        try:
            q = feed.quote(codes[i:i + 60])
            if not q.empty:
                rows.append(q[["代码", "名称", "总市值亿", "流通市值亿"]])
        except Exception as e:  # noqa: BLE001
            log(f"  meta 批次失败 {str(e)[:40]}")
    if not rows:
        return 0
    df = pd.concat(rows, ignore_index=True).rename(
        columns={"代码": "code", "名称": "name", "总市值亿": "total_mv", "流通市值亿": "float_mv"})
    df["board"] = df["code"].str[:2]
    df["updated_at"] = pd.Timestamp.now()
    # 不能用 INSERT OR REPLACE：会整行覆盖，把 industry_map.py 填好的行业抹成 NULL
    # （2026-11-23 复盘：每天跑一次就把涨停/龙虎榜这些票的行业清空，A 类扫描恒空）
    n = store.merge_preserve(con, "stk_meta", df, ["code"], protected=["industry"])
    log(f"stk_meta: {n} 只（保留已有行业）")
    return n


def check_pools(con) -> pd.DataFrame:
    """池子 vs 基准表 交叉校验：名称不一致 / 同名不同码"""
    bad = con.execute("""
        SELECT p.date, p.code, p.name AS 池子名称, m.name AS 实际名称, p.lbc, p.fund
        FROM zt_pool p JOIN stk_meta m ON p.code = m.code
        WHERE p.name <> m.name
        ORDER BY p.date DESC
    """).df()
    dup = con.execute("""
        SELECT date, name, count(*) c, string_agg(code, ',') codes
        FROM zt_pool GROUP BY 1,2 HAVING c > 1 ORDER BY date DESC
    """).df()
    log(f"校验：名称错配 {len(bad)} 条；同日同名 {len(dup)} 组")
    if len(bad):
        log("  错配示例：\n" + bad.head(5).to_string(index=False))
    return bad


def fetch_bars(con, codes: list[str], n: int = 160):
    rows, fail = [], 0
    for i, c in enumerate(codes):
        try:
            k = feed._tx_kline(c, "day", n, "qfq")
            if k.empty or len(k) < 3:
                # 北交所/异常回退新浪
                k = feed.sina_daily(c, min(n, 1023))
                src = "sina"
            else:
                src = "tx_qfq"
            if k.empty:
                fail += 1
                continue
            k = k.copy()
            k["code"] = c
            k["source"] = src
            k["pct"] = k["收盘"].pct_change() * 100
            k = k.rename(columns={"日期": "date", "开盘": "open", "最高": "high",
                                  "最低": "low", "收盘": "close", "成交量": "volume"})
            k["amount"] = None
            k["turnover"] = None
            k["float_mv"] = None
            k["adj_factor"] = 1.0
            rows.append(k[["code", "date", "open", "high", "low", "close", "volume",
                           "amount", "pct", "turnover", "float_mv", "adj_factor", "source"]])
        except Exception:  # noqa: BLE001
            fail += 1
        if (i + 1) % 100 == 0:
            log(f"  日K进度 {i+1}/{len(codes)} 失败{fail}")
        time.sleep(0.05)
    if not rows:
        return 0
    df = pd.concat(rows, ignore_index=True)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    nrow = store.upsert(con, "bar_daily", df, ["code", "date"])
    log(f"日K: {nrow} 行 / {len(rows)} 只 / 失败 {fail}")
    return nrow


def fetch_index(con, n: int = 500):
    rows = []
    for code in INDEXES:
        try:
            k = feed._tx_kline(code, "day", n, "")
            if k.empty:
                continue
            k = k.rename(columns={"日期": "date", "收盘": "close"})
            k["index_code"] = code
            k["pct"] = k["close"].pct_change() * 100
            rows.append(k[["index_code", "date", "close", "pct"]])
        except Exception as e:  # noqa: BLE001
            log(f"  {code} 失败 {str(e)[:40]}")
    if rows:
        df = pd.concat(rows, ignore_index=True)
        df["date"] = pd.to_datetime(df["date"]).dt.date
        store.upsert(con, "idx_daily", df, ["index_code", "date"])
        log(f"指数: {len(df)} 行")


# ---------------------------------------------------------------- 派生

def build_market_daily(con):
    con.execute("""
    INSERT OR REPLACE INTO market_daily
    WITH d AS (SELECT DISTINCT date FROM bar_daily),
    z AS (SELECT date, count(*) FILTER (WHERE is_zt) zt_n, max(lbc) FILTER (WHERE is_zt) max_lbc FROM zt_derived GROUP BY 1),
    t AS (SELECT date, count(*) FILTER (WHERE is_dt) dt_n FROM zt_derived GROUP BY 1),
    b AS (SELECT date, count(*) FILTER (WHERE is_zb) zb_n FROM zt_derived GROUP BY 1),
    i AS (SELECT date, max(CASE WHEN index_code='sh000001' THEN pct END) sh_pct,
                 max(CASE WHEN index_code='sz399006' THEN pct END) cyb_pct
          FROM idx_daily GROUP BY 1),
    bd AS (SELECT date,
                  count(*) FILTER (WHERE pct > 0) up_n,
                  count(*) FILTER (WHERE pct < 0) down_n,
                  count(*) FILTER (WHERE pct = 0) flat_n,
                  round(median(pct), 2) median_pct,
                  sum(amount) amount
           FROM bar_daily GROUP BY 1)
    SELECT d.date, bd.up_n, bd.down_n, bd.flat_n,
           coalesce(z.zt_n,0), coalesce(t.dt_n,0), coalesce(b.zb_n,0),
           z.max_lbc, bd.median_pct, bd.amount, i.sh_pct, i.cyb_pct
    FROM d LEFT JOIN z USING(date) LEFT JOIN t USING(date)
           LEFT JOIN b USING(date) LEFT JOIN i USING(date) LEFT JOIN bd USING(date)
    """)
    log("市场环境表已重建: " + str(con.execute("SELECT count(*) FROM market_daily").fetchone()[0]))


def build_feat_zt(con):
    z = con.execute("SELECT * FROM zt_pool").df()
    if z.empty:
        return
    z["date"] = pd.to_datetime(z["date"])
    # —— 数据质量：名称与代码必须一致；同日同名去重（东财池子偶发错配/重复）
    meta = con.execute("SELECT code, name FROM stk_meta").df()
    if not meta.empty:
        z = z.merge(meta.rename(columns={"name": "meta_name"}), on="code", how="left")
        bad = z["meta_name"].notna() & (z["name"] != z["meta_name"])
        if bad.any():
            log(f"  剔除名称错配 {int(bad.sum())} 条：{z.loc[bad, ['code', 'name', 'meta_name']].head(3).to_dict('records')}")
            z = z[~bad]
        z = z.drop(columns=["meta_name"])
    z = z.drop_duplicates(subset=["date", "code"])
    codes = z["code"].unique().tolist()
    ph = ",".join(["?"] * len(codes))
    b = con.execute(f"""
        SELECT code, date, open, high, low, close FROM bar_daily
        WHERE code IN ({ph}) ORDER BY code, date
    """, codes).df()
    if b.empty:
        log("特征: 无日K，跳过")
        return
    b["date"] = pd.to_datetime(b["date"])
    b = b.sort_values(["code", "date"])
    g = b.groupby("code", group_keys=False)
    b["next_date"] = g["date"].shift(-1)
    b["next_open"] = g["open"].shift(-1)
    b["next_close"] = g["close"].shift(-1)
    b["next_high"] = g["high"].shift(-1)
    b["pct_5d"] = g["close"].pct_change(5) * 100
    b["pct_20d"] = g["close"].pct_change(20) * 100
    b = b.rename(columns={"close": "close_t"})

    f = z.merge(b[["code", "date", "close_t", "next_date", "next_open", "next_close",
                   "next_high", "pct_5d", "pct_20d"]], on=["code", "date"], how="left")
    f["next_open_gap"] = (f["next_open"] / f["close_t"] - 1) * 100
    f["next_close_ret"] = (f["next_close"] / f["close_t"] - 1) * 100
    f["next_high_ret"] = (f["next_high"] / f["close_t"] - 1) * 100
    f["fund_ratio"] = f["fund"] / f["float_mv"] * 100
    f["fbt_bucket"] = pd.cut(f["fbt"].fillna(150000),
                             bins=[0, 93500, 100000, 103000, 113000, 130000, 150000, 240000],
                             labels=["09:35前", "09:35-10:00", "10:00-10:30", "10:30-11:00",
                                     "11:00-13:00", "13:00-15:00", "尾盘"])
    # 次日是否涨停
    nz = con.execute("SELECT date, code FROM zt_pool").df()
    nz["date"] = pd.to_datetime(nz["date"])
    nz = nz.rename(columns={"date": "next_date", "code": "code"})
    nz["next_zt"] = True
    f = f.merge(nz, on=["code", "next_date"], how="left")
    f["next_zt"] = f["next_zt"].fillna(False).astype(bool)

    out = f[["date", "code", "name", "lbc", "fbt", "fbt_bucket", "fund_ratio", "turnover",
             "float_mv", "industry", "pct_5d", "pct_20d", "next_open_gap",
             "next_close_ret", "next_zt", "next_high_ret"]].copy()
    out["date"] = out["date"].dt.date
    out["fbt_bucket"] = out["fbt_bucket"].astype(str)
    con.execute("DELETE FROM feat_zt")          # 派生表整体重建，避免旧行残留
    nrow = store.upsert(con, "feat_zt", out, ["date", "code"])
    log(f"特征表: {nrow} 行（有次日数据的 {out['next_close_ret'].notna().sum()} 行）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--only", default="all")
    a = ap.parse_args()

    con = store.connect()
    store.init_schema(con)

    dates = feed.trade_dates(a.days)
    log(f"交易日 {dates[0]} ~ {dates[-1]}（{len(dates)} 天）")

    if a.only in ("all", "pools"):
        fetch_pools(con, dates)
    if a.only in ("all", "lhb"):
        # 龙虎榜：逐日抓取并带日期落库
        rows = []
        for d in dates:
            try:
                df = feed.dragon_tiger(d)
                if not df.empty:
                    df["date"] = d
                    rows.append(df)
            except Exception as e:  # noqa: BLE001
                log(f"  {d} 龙虎榜失败 {str(e)[:40]}")
            time.sleep(0.15)
        if rows:
            df = pd.concat(rows, ignore_index=True)
            df = df.rename(columns={"代码": "code", "名称": "name", "涨跌幅": "pct",
                                    "龙虎榜净买入": "net_buy", "龙虎榜买入": "buy",
                                    "龙虎榜卖出": "sell", "上榜原因": "reason", "解读": "explain"})
            df["date"] = pd.to_datetime(df["date"]).dt.date
            n = store.upsert(con, "lhb", df[["date", "code", "name", "pct", "net_buy",
                                             "buy", "sell", "reason", "explain"]],
                             ["date", "code", "reason"])
            log(f"龙虎榜: {n} 行")
    if a.only in ("all", "index"):
        fetch_index(con)
    if a.only in ("all", "bars"):
        codes = con.execute("""
            SELECT code FROM zt_pool UNION SELECT code FROM dt_pool UNION SELECT code FROM zb_pool
            UNION SELECT code FROM lhb
        """).df()["code"].tolist()
        log(f"待抓日K标的: {len(codes)}")
        fetch_bars(con, codes, n=160)
    if a.only in ("all", "mkt"):
        build_market_daily(con)
    if a.only in ("all", "meta"):
        fetch_meta(con)
        check_pools(con)
    if a.only in ("all", "feat"):
        build_feat_zt(con)

    print(store.stats(con).to_string(index=False))
    con.close()


if __name__ == "__main__":
    main()
