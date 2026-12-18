# -*- coding: utf-8 -*-
"""
本地行情库（DuckDB）
- 单文件库：db/market.duckdb（列存、支持 SQL、单机零运维）
- 冷备/交换：db/parquet/<table>/*.parquet（夜间导出，可直接给 polars/pandas 读）
- 内存策略：memory_limit=4GB、threads=8，15.6GB 内存机器上可与其它程序共存

用法：
    from store import connect, init_schema, upsert
    con = connect(); init_schema(con)
    upsert(con, "bar_daily", df, keys=["code", "date"])
"""
from __future__ import annotations

import os
import time

import duckdb
import pandas as pd

from settings import BASE, DB_DIR, DB_PATH

PQ_DIR = os.path.join(DB_DIR, "parquet")
os.makedirs(DB_DIR, exist_ok=True)
os.makedirs(PQ_DIR, exist_ok=True)

SCHEMA = """
CREATE TABLE IF NOT EXISTS stk_meta (
    code VARCHAR, name VARCHAR, board VARCHAR, industry VARCHAR,
    float_mv DOUBLE, total_mv DOUBLE, updated_at TIMESTAMP,
    PRIMARY KEY (code)
);

-- 日线（不复权原始价 + 复权因子，回测时再算）
CREATE TABLE IF NOT EXISTS bar_daily (
    code VARCHAR, date DATE,
    open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
    volume DOUBLE,          -- 手
    amount DOUBLE,          -- 元
    pct DOUBLE,             -- 涨跌幅 %
    turnover DOUBLE,        -- 换手率 %
    float_mv DOUBLE,        -- 流通市值 元
    adj_factor DOUBLE,      -- 复权因子（前复权用，缺省 1）
    source VARCHAR,
    PRIMARY KEY (code, date)
);

CREATE TABLE IF NOT EXISTS idx_daily (
    index_code VARCHAR, date DATE, close DOUBLE, pct DOUBLE,
    PRIMARY KEY (index_code, date)
);

-- 涨停池
CREATE TABLE IF NOT EXISTS zt_pool (
    date DATE, code VARCHAR, name VARCHAR,
    price DOUBLE, pct DOUBLE, amount DOUBLE, float_mv DOUBLE, turnover DOUBLE,
    lbc INTEGER,            -- 连板数
    fbt INTEGER,            -- 首次封板时间 HHMMSS
    lbt INTEGER,            -- 最后封板时间
    fund DOUBLE,            -- 封单额 元
    industry VARCHAR,       -- 所属行业
    PRIMARY KEY (date, code)
);

CREATE TABLE IF NOT EXISTS dt_pool (
    date DATE, code VARCHAR, name VARCHAR,
    price DOUBLE, pct DOUBLE, amount DOUBLE, float_mv DOUBLE, turnover DOUBLE,
    lbc INTEGER, fund DOUBLE,
    PRIMARY KEY (date, code)
);

-- 炸板池（盘中冲板未封住）
CREATE TABLE IF NOT EXISTS zb_pool (
    date DATE, code VARCHAR, name VARCHAR,
    price DOUBLE, pct DOUBLE, amount DOUBLE, turnover DOUBLE,
    fbt INTEGER, zbc INTEGER,   -- 首次封板时间 / 炸板次数
    PRIMARY KEY (date, code)
);

-- 龙虎榜
CREATE TABLE IF NOT EXISTS lhb (
    date DATE, code VARCHAR, name VARCHAR, pct DOUBLE,
    net_buy DOUBLE, buy DOUBLE, sell DOUBLE,
    reason VARCHAR, explain VARCHAR,
    PRIMARY KEY (date, code, reason)
);

-- 市场环境（每日一行，由池子+日线派生）
CREATE TABLE IF NOT EXISTS market_daily (
    date DATE PRIMARY KEY,
    up_n INTEGER, down_n INTEGER, flat_n INTEGER,
    zt_n INTEGER, dt_n INTEGER, zb_n INTEGER,
    max_lbc INTEGER, median_pct DOUBLE, amount DOUBLE,
    sh_pct DOUBLE, cyb_pct DOUBLE
);

-- 板块（东财/新浪）
CREATE TABLE IF NOT EXISTS board_daily (
    date DATE, board_code VARCHAR, board_name VARCHAR, kind VARCHAR,
    pct DOUBLE, net_inflow DOUBLE, up_n INTEGER, down_n INTEGER,
    source VARCHAR,
    PRIMARY KEY (date, board_code)
);

CREATE TABLE IF NOT EXISTS ann (
    code VARCHAR, ann_date DATE, title VARCHAR, type VARCHAR, art_code VARCHAR,
    PRIMARY KEY (code, art_code)
);

CREATE TABLE IF NOT EXISTS news (
    id VARCHAR PRIMARY KEY, ts TIMESTAMP, title VARCHAR, summary VARCHAR,
    stocks VARCHAR, url VARCHAR, source VARCHAR
);

-- 预处理特征（涨停样本 + 次日结果），research.py 直接查
CREATE TABLE IF NOT EXISTS feat_zt (
    date DATE, code VARCHAR, name VARCHAR, lbc INTEGER,
    fbt INTEGER, fbt_bucket VARCHAR, fund_ratio DOUBLE,   -- 封单额/流通市值
    turnover DOUBLE, float_mv DOUBLE, industry VARCHAR,
    pct_5d DOUBLE, pct_20d DOUBLE,                         -- 前5/20日涨幅
    next_open_gap DOUBLE, next_close_ret DOUBLE, next_zt BOOLEAN,
    next_high_ret DOUBLE,
    PRIMARY KEY (date, code)
);

-- 次日回顾：建议记录 + 跟踪结果
CREATE TABLE IF NOT EXISTS signals (
    id VARCHAR PRIMARY KEY, signal_date DATE, code VARCHAR, name VARCHAR,
    strategy VARCHAR, score DOUBLE, entry_cond VARCHAR, reason VARCHAR,
    status VARCHAR, created_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS signal_review (
    id VARCHAR, check_date DATE, gap DOUBLE, triggered BOOLEAN, entry_price DOUBLE,
    ret1 DOUBLE, ret3 DOUBLE, ret5 DOUBLE, max_up DOUBLE, max_dd DOUBLE,
    zt_hit BOOLEAN, stop_hit BOOLEAN, tp_hit BOOLEAN, verdict VARCHAR,
    PRIMARY KEY (id, check_date)
);


-- 前复权日线（东财，按需抓取）
CREATE TABLE IF NOT EXISTS bar_qfq (
    code VARCHAR, date DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
    volume DOUBLE, amount DOUBLE,
    PRIMARY KEY (code, date)
);

-- 持仓跟踪
CREATE TABLE IF NOT EXISTS positions (
    id VARCHAR PRIMARY KEY, code VARCHAR, name VARCHAR, open_date DATE, open_price DOUBLE,
    shares INTEGER, stop_price DOUBLE, target_price DOUBLE, note VARCHAR, status VARCHAR,
    closed_date DATE, close_price DOUBLE, pnl_pct DOUBLE
);
"""


def connect(read_only: bool = False, memory_limit: str = "4GB", threads: int = 8,
            retries: int = 6):
    """打开库。被别的进程占着时重试（DuckDB 跨进程单写者）。

    2026-12-03 事故：daily.py 15:35 补跑时库被占用，duckdb.connect 直接抛
    IOException，pythonw 吞掉 traceback，退出码 1、日志一个字没有，
    连停 3 个交易日没人发现。这里做退避重试，最长约 70 秒。
    """
    last = None
    for i in range(retries):
        try:
            con = duckdb.connect(DB_PATH, read_only=read_only)
            break
        except Exception as e:  # noqa: BLE001
            last = e
            msg = str(e)
            if not any(k in msg for k in ("另一个程序正在使用", "Could not set lock", "already open")):
                raise
            if i == retries - 1:
                raise
            time.sleep((3, 5, 10, 20, 30)[min(i, 4)])
    con.execute(f"SET memory_limit='{memory_limit}'")
    con.execute(f"SET threads={threads}")
    con.execute("SET enable_progress_bar=false")
    return con


def init_schema(con):
    for stmt in SCHEMA.split(";"):
        s = stmt.strip()
        if s:
            con.execute(s)


def upsert(con, table: str, df: pd.DataFrame, keys: list[str]) -> int:
    """按主键幂等写入（DuckDB 原生 INSERT OR REPLACE）"""
    if df is None or df.empty:
        return 0
    cols = [c for c in df.columns]
    view = f"_v_{table}"
    con.register(view, df[cols])
    collist = ", ".join(cols)
    con.execute(f"INSERT OR REPLACE INTO {table} ({collist}) SELECT {collist} FROM {view}")
    con.unregister(view)
    return len(df)


def merge_preserve(con, table: str, df: pd.DataFrame, keys: list[str],
                   protected: list[str]) -> int:
    """按主键更新，但 protected 列保留库里已有值。

    INSERT OR REPLACE 会整行替换，未提供的列变 NULL —— fetch_meta 每天跑，
    曾因此把 stk_meta.industry 全部抹成 NULL（2026-11-23 复盘：150 只涨停
    行业全空，A 类扫描恒空）。凡「只更新部分列」的表都该走这个函数。
    """
    if df is None or df.empty:
        return 0
    allcols = list(df.columns)
    upd = [c for c in allcols if c not in keys and c not in protected]
    view = f"_mp_{table}"
    con.register(view, df[allcols])
    if upd:
        setc = ", ".join(f"{c} = _v.{c}" for c in upd)
        where = " AND ".join(f"{table}.{k} = _v.{k}" for k in keys)
        con.execute(f"UPDATE {table} SET {setc} FROM {view} AS _v WHERE {where}")
    collist = ", ".join(allcols)
    notexists = " AND ".join(f"t.{k} = _v.{k}" for k in keys)
    con.execute(f"INSERT INTO {table} ({collist}) SELECT {collist} FROM {view} AS _v "
                f"WHERE NOT EXISTS (SELECT 1 FROM {table} t WHERE {notexists})")
    con.unregister(view)
    return len(df)


def export_parquet(con, table: str) -> str:
    """导出单表到 parquet（覆盖），便于 polars / 外部工具直读"""
    out = os.path.join(PQ_DIR, f"{table}.parquet")
    con.execute(f"COPY (SELECT * FROM {table}) TO '{out}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    return out


def stats(con) -> pd.DataFrame:
    rows = []
    for t in ("bar_daily", "zt_pool", "dt_pool", "zb_pool", "lhb", "market_daily",
              "board_daily", "ann", "news", "feat_zt"):
        try:
            n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            rng = con.execute(f"SELECT min(date), max(date) FROM {t}").fetchone() \
                if t not in ("ann", "news") else ("-", "-")
            rows.append({"表": t, "行数": n, "起始": rng[0], "截止": rng[1]})
        except Exception as e:  # noqa: BLE001
            rows.append({"表": t, "行数": -1, "起始": str(e)[:30], "截止": ""})
    return pd.DataFrame(rows)


if __name__ == "__main__":
    con = connect()
    init_schema(con)
    print(stats(con).to_string(index=False))
    print("DB:", DB_PATH, f"{os.path.getsize(DB_PATH)/1024/1024:.1f} MB")
