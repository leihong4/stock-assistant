# -*- coding: utf-8 -*-
"""看盘 App v2：交互K线/分时、分类指标、跟踪矩阵、规则+改动记录"""
from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import re
import sys
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pandas as pd

BASE = (os.environ.get("STOCK_HOME") or os.environ.get("SA_HOME")
        or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(BASE, "scripts"))
import store  # noqa: E402
from scoring import minute_score as _minute_score  # noqa: E402
import feed   # noqa: E402

_SCAN_CACHE: dict = {}
PER_MODE = 8        # 每模式显示的候选数（固定栏最多占 2 个，竞争栏还能留 6 个）


def conn():
    """App 只读不写：用只读连接，避免和引擎写连接互相锁死。

    DuckDB 单写者：引擎写库期间（每 30 秒一轮 + 全市场补扫约 20 秒），
    只读连接也打不开。这里做短重试，避免页面偶发 500。
    """
    import time as _t
    last = None
    for _ in range(16):          # 最多约 4 秒
        try:
            return store.connect(read_only=True)
        except Exception as e:   # noqa: BLE001
            last = e
            _t.sleep(0.25)
    raise last


def q(sql, params=None):
    con = conn()
    try:
        return con.execute(sql, params or []).df().to_dict(orient="records")
    finally:
        con.close()


def latest_date():
    return str(q("SELECT max(date) d FROM bar_daily")[0]["d"])[:10]


def prev_close(code: str, before: str):
    """某日之前的最后一个收盘价（分时图算涨跌幅基准）"""
    r = q("""SELECT close FROM bar_daily WHERE code=? AND date<?
             ORDER BY date DESC LIMIT 1""", [code, before])
    try:
        return float(r[0]["close"]) if r else None
    except Exception:  # noqa: BLE001
        return None


def clean(o):
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [clean(x) for x in o]
    return o





def _reason_map(con, date: str):
    """异动解读（同花顺 reason_type）：当日没有就回溯最近 5 个交易日

    注意：这是**解释层，不参与打分**。返回 {code: (reason, 日期)}。
    """
    try:
        df = con.execute("""
            WITH d5 AS (
                SELECT DISTINCT date FROM bar_daily WHERE date <= ?
                ORDER BY date DESC LIMIT 5
            )
            SELECT t.code, t.reason, t.date
            FROM ths_reason t JOIN d5 ON d5.date = t.date
            WHERE t.direction = 'up' AND t.reason IS NOT NULL AND t.reason <> '未标注'
            ORDER BY t.date DESC
        """, [date]).df()
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for _, r in df.iterrows():
        c = r["code"]
        if c in out:
            continue                      # 已取到最近一条
        out[c] = (r["reason"], str(r["date"])[:10])
    return out


def _phase(out: dict, date: str) -> dict:
    """给荐股结果打上阶段标记：盘前日K预测 / 盘中日K+分时预测"""
    today = str(datetime.now().date())
    hm = datetime.now().strftime("%H:%M")
    out["phase"] = "live" if (str(date) == today and "09:15" <= hm <= "15:05") else "pre"
    return out


def _trim_cache(keep: int = 4):
    """内存扫描缓存最多保留 N 天，防止长期运行内存膨胀"""
    if len(_SCAN_CACHE) <= keep:
        return
    for k in sorted(_SCAN_CACHE.keys())[:-keep]:
        _SCAN_CACHE.pop(k, None)


def _num(v):
    """NA/NaN 安全转数字"""
    try:
        if v is None:
            return None
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except Exception:  # noqa: BLE001
        return None


# ---------------- 1. 荐股 ----------------
def api_today(date: str = ""):
    date = date or latest_date()
    con = conn()
    try:
        # 数据版本 = 日K行数 + 涨停推导数；任一表更新都会让缓存失效
        try:
            cov = int(con.execute("SELECT count(*) FROM bar_daily WHERE date=?", [date]).fetchone()[0])
            try:
                zt_n = int(con.execute(
                    "SELECT count(*) FILTER (WHERE is_zt) FROM zt_derived WHERE date=?", [date]).fetchone()[0])
            except Exception:  # noqa: BLE001
                zt_n = -1
            cov = f"{cov}_{zt_n}"
            # 题材数据也算进版本号：ths_reason 后补（收盘后/次日补抓）时必须让缓存失效，
            # 否则 A 类的题材热度会一直读到旧结果（2026-11-30 踩过）
            try:
                th_n = int(con.execute("SELECT count(*) FROM ths_reason WHERE date=?",
                                       [date]).fetchone()[0])
                cov = f"{cov}_{th_n}"
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            cov = 0
        hit = _SCAN_CACHE.get(date)
        if hit and hit.get("_cov") == cov:
            return _phase(hit, date)
        cache = os.path.join(BASE, "outputs", f"scan_cache_{date}.json")
        try:
            if os.path.exists(cache):
                with open(cache, encoding="utf-8") as f:
                    disk = json.load(f)
                if disk.get("_cov") == cov and cov > 0:
                    _SCAN_CACHE[date] = disk
                    _trim_cache()
                    return _phase(disk, date)
        except Exception:  # noqa: BLE001
            pass
        import scan as S
        df = S.cat_metrics(con, date)
        sent = S.sentiment(con, date)
        res = {"A": S.pick_A(df), "B": S.pick_B(df, bool(sent.get("strong"))),
               "C": S.pick_C(df), "D": S.pick_D(df),
               "E": S.pick_E(df), "F": S.pick_F(df), "G": S.pick_G(df), "H": S.pick_H(df), "I": S.pick_I(df)}
        pen = S.seat_penalty(con, date)
        if pen:
            res = {k: S.apply_seat_penalty(v, pen) for k, v in res.items()}
        # 时段名额（固定栏）：引擎在三个时段各给每模式 2 个
        slots = {}
        try:
            sdf = con.execute("""
                SELECT mode, slot_window AS win, code, name, price, reason,
                       strftime('%H:%M', created_at) AS t
                FROM slot_pick WHERE date = ? ORDER BY slot_window, created_at
            """, [date]).df()
            for _, r in sdf.iterrows():
                slots.setdefault(r["mode"], []).append({
                    "code": r["code"], "name": r.get("name") or r["code"][2:],
                    "window": r["win"], "price": _num(r["price"]),
                    "reason": r["reason"], "time": r["t"],
                })
        except Exception:  # noqa: BLE001
            slots = {}
        cats = {}
        BUY_STATE = {"A": "涨停打板（不等回踩）", "B": "等回踩 MA15/20", "C": "盘中放量确认",
                     "D": "回踩缩量分批", "E": "等止跌阳线", "F": "二波启动盘中确认",
                     "G": "回踩 MA10/20 缩量接；加速首日可小仓埋伏",
                     "H": "贴 MA30 缩量回踩接，破 MA30 走",
                     "I": "连阳慢涨，回踩 5 日线不破可接，破 MA20 走"}
        for k, d in res.items():
            rows = []
            fixed_codes = {f["code"] for f in slots.get(k, [])}
            n_fixed = len(fixed_codes)
            if fixed_codes:
                d = d[~d["code"].isin(fixed_codes)]
            for _, r in d.head(max(0, PER_MODE - n_fixed)).iterrows():
                pctv = _num(r.get("pct")) or 0
                bs = BUY_STATE.get(k, "观察")
                if k == "A":
                    bs = "涨停打板（不等回踩）"
                elif pctv >= 7:
                    bs = "已大涨，勿追；等回踩"
                elif pctv <= -4:
                    bs = "仍在下跌，等止跌"
                rows.append({
                    "code": r["code"], "name": r.get("name") or r["code"][2:],
                    "price": round(float(r["c"]), 2), "pct": round(float(r["pct"]), 2),
                    "score": round(float(r["score"]), 1),
                    "industry": r.get("industry") or "-",
                    "zt10": int(r["zt10"]), "vol_ratio": round(float(r["vol_ratio"]), 2),
                    "range20": round(float(r["range20"]), 1), "dev20": round(float(r["dev20"]), 1),
                    "board_zt": int(r["板块_涨停数"]),
                    "lbc": _num(r.get("lbc")),
                    "fund_ratio": (round(_num(r.get("fund_ratio")), 2) if _num(r.get("fund_ratio")) is not None else None),
                    "fbt": (_num(r.get("fbt")) and int(_num(r.get("fbt"))) or None),
                    "ret60": round(float(r["ret60"]), 1), "dd_hi20": round(float(r["dd_hi20"]), 1),
                    "amt_pct": round(float(r["amt_pct"]), 2),
                    "ma30_slope": (_num(r.get("ma30_slope")) if _num(r.get("ma30_slope")) is not None else None),
                    "dev30_now": (_num(r.get("dev30_now")) if _num(r.get("dev30_now")) is not None else None),
                    "lo_rise": (_num(r.get("lo_rise")) if _num(r.get("lo_rise")) is not None else None),
                    "up15": (_num(r.get("up15")) if _num(r.get("up15")) is not None else None),
                    "ret20": (_num(r.get("ret20")) if _num(r.get("ret20")) is not None else None),
                    "vol_cv_r": (_num(r.get("vol_cv_r")) if _num(r.get("vol_cv_r")) is not None else None),
                    "amt20": (round(_num(r.get("amt20")), 2) if _num(r.get("amt20")) is not None else None),
                    "dev15": round(float(r["dev15"]), 1) if _num(r.get("dev15")) is not None else None,
                    "dev30": round(float(r["dev30"]), 1) if _num(r.get("dev30")) is not None else None,
                    "ma30_lo": round(float(r["ma30_lo"]), 1) if _num(r.get("ma30_lo")) is not None else None,
                    "lbc_max12": _num(r.get("lbc_max12")),
                    "buy_state": ("砸盘王在榜·" if r.get("seat_flag") else "") + bs,
                    "scenario": r.get("scenario") or "",
                })
            cats[k] = rows
        env = q("""SELECT up_n, down_n, zt_n, dt_n, max_lbc, median_pct, sh_pct
                   FROM market_daily ORDER BY date DESC LIMIT 1""")
        _today = str(datetime.now().date())
        _hm = datetime.now().strftime("%H:%M")
        phase = "live" if (date == _today and "09:15" <= _hm <= "15:05") else "pre"
        out = {"date": date, "phase": phase, "env": env[0] if env else {},
               "cats": cats, "slots": slots}
        try:  # 板块强度：先看钱往哪去（用户 2026-11-23 要求）
            import sector as SC
            # 优先用盘中实时报价（引擎每 ~30 分钟落库）；没有实时数据才退回上一交易日收盘
            live_df, live_ts = SC.sector_strength_live(con)
            if not live_df.empty:
                sdf = live_df
                out["sectors_src"] = f"实时 {live_ts}"
            else:
                sdf = SC.sector_strength(con, date)
                out["sectors_src"] = f"{date} 收盘"
            if not sdf.empty:
                out["sectors"] = [
                    {"name": r["industry"], "zt": int(r["zt"]), "n": int(r["n"]),
                     "med_pct": float(r["med_pct"]), "up_ratio": float(r["up_ratio"]),
                     "amt_ratio": float(r["amt_ratio"]), "score": round(float(r["score"]), 1)}
                    for _, r in sdf.head(6).iterrows()
                ]
                out["weak_sectors"] = [
                    {"name": r["industry"], "zt": int(r["zt"]), "med_pct": float(r["med_pct"]),
                     "score": round(float(r["score"]), 1)}
                    for _, r in sdf.tail(3).iterrows()
                ]
        except Exception as e:  # noqa: BLE001
            out["sectors_error"] = f"{type(e).__name__}: {e}"
        out["_cov"] = cov
        _SCAN_CACHE[date] = out
        _trim_cache()
        try:
            tmp = cache + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(clean(out), f, ensure_ascii=False)
            os.replace(tmp, cache)          # 原子写，避免读到半个文件
        except Exception:
            pass
        return out
    finally:
        con.close()


# ---------------- 1.5 荐股：按日期看（过去=定型，未来=动态） ----------------
def _board_dates(con, n: int = 8):
    """最近有信号的交易日（倒序）+ 下一交易日"""
    rows = con.execute("""
        SELECT DISTINCT signal_date FROM signals ORDER BY signal_date DESC LIMIT ?
    """, [n]).fetchall()
    dates = [str(r[0])[:10] for r in rows]
    latest = con.execute("SELECT max(date) FROM bar_daily").fetchone()[0]
    latest = str(latest)[:10] if latest else None
    nxt = None
    if latest:
        from datetime import date as _dt, timedelta as _td
        d0 = datetime.strptime(latest, "%Y-%m-%d").date() + _td(days=1)
        while d0.weekday() >= 5:
            d0 += _td(days=1)
        nxt = str(d0)
    return dates, latest, nxt


# ---------------- 1.4 盘中实时口径（2026-11-27 修） ----------------
# bar_daily 只有收盘后 daily.py（15:35）才写入当天那一行，盘中它必然还停在前一交易日。
# 所以「现在是不是盘中」只能看墙钟 + 今日有没有实时行情（引擎写的 live_quote），
# 绝不能用 max(bar_daily.date) == today 判断——那样盘中恒为 False，整页退化成盘前：
# 日期药丸恒标「待开盘」、分时/综合分恒空、引擎状态不显示、现价恒是昨日收盘。
SESSION_OPEN, SESSION_CLOSE = "09:15", "15:05"

_BOARD_SQL = """
WITH base AS (
  SELECT q.code, q.price, q.pct, b.close AS pc, coalesce(m.name,'') AS name
  FROM live_quote q
  JOIN bar_daily b ON b.code = q.code AND b.date = (SELECT max(date) FROM bar_daily)
  LEFT JOIN stk_meta m ON m.code = q.code
  WHERE q.date = ?
), j AS (
  SELECT code, price, pct, pc, name,
    CASE WHEN code LIKE 'bj%' THEN 0.30
         WHEN substr(code,3,2) IN ('30','68') THEN 0.20
         WHEN name LIKE 'ST%' OR name LIKE '*ST%' THEN 0.05
         ELSE 0.10 END AS r
  FROM base
), k AS (
  SELECT *, floor(pc*(1+r)*100+0.5)/100 AS lp, floor(pc*(1-r)*100+0.5)/100 AS dp FROM j
)
SELECT count(*) FILTER (WHERE pct > 0) AS up_n,
       count(*) FILTER (WHERE pct < 0) AS down_n,
       count(*) FILTER (WHERE pct = 0) AS flat_n,
       count(*) FILTER (WHERE abs(price - lp) < 0.005) AS zt_n,
       count(*) FILTER (WHERE abs(price - dp) < 0.005) AS dt_n,
       round(median(pct), 2) AS median_pct
FROM k
"""

def _is_live_now(con, today: str, hm: str) -> bool:
    """是否处于盘中：墙钟在 09:15–15:05，且今日已有实时行情（说明今天是交易日且引擎在跑）"""
    if not (SESSION_OPEN <= hm <= SESSION_CLOSE):
        return False
    try:
        n = con.execute("SELECT count(*) FROM live_quote WHERE date=?", [today]).fetchone()[0]
    except Exception:  # noqa: BLE001
        return False
    return int(n) > 0


def _live_map(con, today: str) -> dict:
    """今日实时价/涨幅：引擎状态表（约 30 秒级）优先，全市场快照（约 30 分钟级）兜底"""
    out = {}
    try:
        for r in con.execute("SELECT code, price, pct, updated_at FROM live_quote WHERE date=?",
                             [today]).fetchall():
            out[r[0]] = {"price": _num(r[1]), "pct": _num(r[2]),
                         "src": "快照", "ts": str(r[3])[11:19] if r[3] else ""}
    except Exception:  # noqa: BLE001
        pass
    try:
        prev = dict(con.execute(
            "SELECT code, close FROM bar_daily WHERE date="
            "(SELECT max(date) FROM bar_daily WHERE date < ?)", [today]).fetchall())
        for r in con.execute("SELECT code, last_price, last_update FROM intraday_signal "
                             "WHERE date=?", [today]).fetchall():
            p, pc = _num(r[1]), _num(prev.get(r[0]))
            if not (p and pc):
                continue
            ts = str(r[2])[11:19] if r[2] else ""
            cur = out.get(r[0])
            if cur and cur.get("ts") and ts and ts < cur["ts"]:
                continue
            out[r[0]] = {"price": round(p, 2), "pct": round((p / pc - 1) * 100, 2),
                         "src": "引擎", "ts": ts}
    except Exception:  # noqa: BLE001
        pass
    return out


_INDEX_CACHE = {"ts": 0.0, "val": None}


def _live_index_pct():
    """上证指数实时涨幅。feed 对 sh000001 会回成 sz000001（代码列标错），按名称校验后再用。

    腾讯 WAF 抽风时 feed.quote 自带 10 秒超时 + 重试，会把整页拖到 20 秒。
    所以放到子线程里取，最多等 1.2 秒；取到就缓存 20 秒，取不到就沿用上一次的值。
    """
    import threading
    import time as _t

    if _INDEX_CACHE["val"] is not None and _t.time() - _INDEX_CACHE["ts"] <= 20:
        return _INDEX_CACHE["val"]
    box = {}

    def _work():
        try:
            q = feed.quote(["sh000001"])
            if not q.empty and "上证" in str(q["名称"].iloc[0]):
                box["v"] = _num(q["涨跌幅"].iloc[0])
        except Exception:  # noqa: BLE001
            pass

    th = threading.Thread(target=_work, daemon=True)
    th.start()
    th.join(1.2)
    if box.get("v") is not None:
        _INDEX_CACHE.update({"ts": _t.time(), "val": box["v"]})
    return _INDEX_CACHE["val"]


def _live_env(con, today: str) -> dict:
    """盘中环境四卡：直接用今日实时快照算，涨停/跌停按「涨停价=前收×(1+r) 四舍五入」判定
    （与 derive_zt 同口径，不用「涨幅≥9.8%」）"""
    out = {}
    try:
        r = con.execute(_BOARD_SQL, [today]).fetchone()
        if r:
            out.update({"up_n": int(r[0] or 0), "down_n": int(r[1] or 0), "flat_n": int(r[2] or 0),
                        "zt_n": int(r[3] or 0), "dt_n": int(r[4] or 0),
                        "median_pct": float(r[5]) if r[5] is not None else None})
    except Exception:  # noqa: BLE001
        return {}
    try:
        # 最高连板：今日涨停里「昨日连板 + 1」的最大值（首板=1）
        lb = con.execute("""
            WITH base AS (
              SELECT q.code, q.price, b.close AS pc, coalesce(m.name,'') AS name
              FROM live_quote q
              JOIN bar_daily b ON b.code = q.code AND b.date = (SELECT max(date) FROM bar_daily)
              LEFT JOIN stk_meta m ON m.code = q.code
              WHERE q.date = ?
            ), k AS (
              SELECT code, price, pc, floor(pc*(1+
                CASE WHEN code LIKE 'bj%' THEN 0.30
                     WHEN substr(code,3,2) IN ('30','68') THEN 0.20
                     WHEN name LIKE 'ST%' OR name LIKE '*ST%' THEN 0.05
                     ELSE 0.10 END)*100+0.5)/100 AS lp
              FROM base
            )
            SELECT coalesce(max(coalesce(d.lbc,0)+1), 0)
            FROM k LEFT JOIN zt_derived d
              ON d.code = k.code AND d.date = (SELECT max(date) FROM zt_derived)
            WHERE abs(k.price - k.lp) < 0.005
        """, [today]).fetchone()
        out["max_lbc"] = int(lb[0] or 0) if lb else None
    except Exception:  # noqa: BLE001
        out["max_lbc"] = None
    out["sh_pct"] = _live_index_pct()
    return out


def api_board(view: str = "auto", date: str = ""):
    """date 选定后自动决定形态：
       · 该日已收盘（<= 库内最新交易日）→ 定型（冻结的 固定栏 + 竞争栏 + 结果）
       · 该日尚未开盘（> 库内最新交易日）→ 动态（池子=最近收盘，时段名额为空）
       · 该日=今天且盘中 → 动态（日K+分时预测）"""
    con = conn()
    try:
        dates, latest, nxt = _board_dates(con)
        today = str(datetime.now().date())
        hm = datetime.now().strftime("%H:%M")
        # 只看墙钟 + 今日有没有实时行情；bar_daily 盘中永远是昨天，不能用来判盘中
        is_live = _is_live_now(con, today, hm)
        live_today = False
        try:
            live_today = int(con.execute("SELECT count(*) FROM live_quote WHERE date=?",
                                         [today]).fetchone()[0]) > 0
        except Exception:  # noqa: BLE001
            live_today = False
        # 默认选哪一天：盘中/收盘后看当天；盘前看下一交易日
        if not date:
            if is_live or latest == today:
                date = today
            else:
                date = nxt or latest or ""
        # 定型 = 该日已收盘入库（<= 库内最新交易日）；否则动态。
        # 注意：盘中 today > latest（当天K线还没入库），所以今天只会走动态，不会被误判成定型。
        mode = "static" if (latest and date <= latest) else "dynamic"
        # 盘中 / 盘前 / 收盘待入库（15:05 后 daily.py 入库前）——与「定型/动态」无关的客观状态
        if is_live:
            session = "live"
        elif live_today and hm > SESSION_CLOSE:
            session = "post"
        else:
            session = "pre"

        # 异动解读：解释层，不参与打分；当日没有回溯最近 5 个交易日
        rdate = date if mode == "static" else (latest or date)
        reasons = _reason_map(con, rdate)

        if mode == "static":
            rows = con.execute("""
                SELECT s.signal_date AS date, s.code, s.name, s.strategy AS mode, s.score,
                       s.reason, s.status,
                       coalesce(CAST(r.triggered AS INTEGER), -1) AS trig,
                       r.gap, r.ret1, r.ret3, r.ret5, r.verdict
                FROM signals s LEFT JOIN signal_review r ON r.id = s.id
                WHERE s.signal_date = ?
                ORDER BY s.strategy, s.score DESC
            """, [date]).df()
            slots = con.execute("""
                SELECT mode, slot_window AS win, code, name, price, reason
                FROM slot_pick WHERE date = ? ORDER BY slot_window, created_at
            """, [date]).df()
            out = []
            for _, r in rows.iterrows():
                out.append({
                    "date": str(r["date"])[:10], "code": r["code"], "name": r["name"],
                    "mode": str(r["mode"]).split("_")[0], "score": _num(r["score"]),
                    "verdict": r["verdict"],
                    "triggered": None if int(r["trig"]) < 0 else bool(int(r["trig"])),
                    "gap": _num(r["gap"]), "ret1": _num(r["ret1"]),
                    "ret3": _num(r["ret3"]), "ret5": _num(r["ret5"]), "status": r["status"],
                    "reason": (reasons.get(r["code"]) or (None, None))[0],
                    "reason_date": (reasons.get(r["code"]) or (None, None))[1],
                })
            sl = [{"mode": r["mode"], "window": r["win"], "code": r["code"], "name": r["name"],
                   "price": _num(r["price"]), "reason": r["reason"]}
                  for _, r in slots.iterrows()]
            return {"date": date, "mode": "static", "phase": "closed",
                    "session": session, "dates": dates, "next": nxt, "today": today,
                    "rows": out, "slots": sl}

        # 动态：池子=最近收盘扫描；名额=该日期（未来日期自然为空）
        pool_date = latest or date
        pool = api_today(pool_date)
        live = _live_map(con, today) if date == today else {}   # 今日在交易就用今日价
        live_states = {}
        if date == today:
            try:
                sdf = con.execute("""
                    SELECT s.code, s.state, s.last_price, s.reason
                    FROM intraday_signal s WHERE s.date = ?
                """, [today]).df()
                live_states = {r["code"]: {"state": r["state"], "price": _num(r["last_price"]),
                                           "reason": r["reason"]}
                               for _, r in sdf.iterrows()}
            except Exception:  # noqa: BLE001
                live_states = {}
        slots = {}
        try:                      # 名额按「目标日」取：明天开盘前自然是空的
            sdf = con.execute("""
                SELECT mode, slot_window AS win, code, name, price, reason
                FROM slot_pick WHERE date = ? ORDER BY slot_window, created_at
            """, [date]).df()
            for _, r in sdf.iterrows():
                slots.setdefault(r["mode"], []).append({
                    "code": r["code"], "name": r["name"], "window": r["win"],
                    "price": _num(r["price"]), "reason": r["reason"], "time": ""})
        except Exception:  # noqa: BLE001
            slots = {}
        # 分时承接分（快照口径：均价 / 今开 / 量比），与日K评分合流
        lq = {}
        try:
            if not (is_live and date == today):
                raise RuntimeError("盘前不做分时评分")   # 昨日分时不能冒充今日承接
            qdf = con.execute("""SELECT code, price, pct, avg_price, open_price, vol_ratio
                                 FROM live_quote WHERE date=?""", [today]).df()
            for _, r in qdf.iterrows():
                lq[r["code"]] = (_num(r["price"]), _num(r["avg_price"]),
                                 _num(r["open_price"]), _num(r["vol_ratio"]))
        except Exception:  # noqa: BLE001
            lq = {}

        use_live = bool(live)          # 今天在交易/刚收盘，有今日实时价
        modes = {}
        for k, rows in (pool.get("cats") or {}).items():
            fixed = slots.get(k, [])
            fixed_codes = {f["code"] for f in fixed}
            cand = [row for row in rows if row["code"] not in fixed_codes]
            if not cand:
                modes[k] = []
                continue
            ks = sorted((row.get("score") or 0) for row in cand)
            n = len(ks)
            out_rows = []
            for row in cand:
                ksc = row.get("score") or 0
                kpct = 100.0 * sum(1 for x in ks if x <= ksc) / n      # 模式内百分位
                p_, a_, o_, v_ = lq.get(row["code"], (None, None, None, None))
                msc = _minute_score(p_, a_, o_, v_) if p_ else None
                rank_score = 0.5 * kpct + 0.5 * (msc if msc is not None else kpct)
                # 综合分只在盘中且样本 ≥3 时才给：盘前是草稿（只有日K），
                # 单/两只候选的百分位没有意义（否则唯一只票恒为 100）
                total = round(rank_score, 1) if (is_live and n >= 3) else None
                q_ = live.get(row["code"]) or {}
                st = live_states.get(row["code"]) or {}
                # 现价/涨幅用今日实时，不再拿昨日收盘冒充
                lp = q_.get("price") if q_ else None
                lpct = q_.get("pct") if q_ else None
                bs = row.get("buy_state") or ""
                cur = lpct if lpct is not None else (row.get("pct") or 0)
                if k == "A":
                    # A 类买点就是打板，不用「涨多了等回踩」那套（那是 F 二波的事）
                    scn = row.get("scenario") or ""
                    core = "已封板，打板即买点" if cur >= 9.5 else "涨停打板（不等回踩）"
                    bs = (f"[{scn}] " if scn else "") + core
                elif cur >= 7:
                    bs = ("砸盘王在榜·" if "砸盘王" in bs else "") + "已大涨，勿追；等回踩"
                elif cur <= -4:
                    bs = ("砸盘王在榜·" if "砸盘王" in bs else "") + "今日仍在下跌，等止跌"
                out_rows.append({**row,
                                 "price": round(lp, 2) if lp is not None else row.get("price"),
                                 "pct": round(lpct, 2) if lpct is not None else row.get("pct"),
                                 "price_src": q_.get("src", "") if q_ else "",
                                 "price_ts": q_.get("ts", "") if q_ else "",
                                 "buy_state": bs,
                                 "score_raw": round(float(ksc), 1),
                                 # 日K分统一成 0-100 的模式内百分位（跨模式可比）；样本<3 不给
                                 "k_score": round(kpct, 1) if n >= 3 else None,
                                 "m_score": msc,
                                 "total": total,
                                 "_rank": rank_score,
                                 "state": st.get("state"),
                                 "live_price": st.get("price"),
                                 "engine_note": st.get("reason"),
                                 "reason": (reasons.get(row["code"]) or (None, None))[0],
                                 "reason_date": (reasons.get(row["code"]) or (None, None))[1]})
            out_rows.sort(key=lambda r: r["_rank"], reverse=True)
            modes[k] = out_rows[:max(0, PER_MODE - len(fixed))]
        env = pool.get("env") or {}
        if is_live and date == today:
            env = {**env, **{kx: vx for kx, vx in _live_env(con, today).items() if vx is not None}}
        return {"date": date, "mode": "dynamic", "pool_date": pool_date,
                "phase": session, "session": session, "today": today,
                "dates": dates, "next": nxt, "slots": slots, "modes": modes,
                "cand_ts": (max((v.get("ts") or "") for v in live.values()) if live else ""),
                "sectors": pool.get("sectors") or [],
                "sectors_src": pool.get("sectors_src", ""),
                "env": env}
    finally:
        con.close()


# ---------------- 2. 图表数据 ----------------
_TZ_OFFSET = int(datetime.now().astimezone().utcoffset().total_seconds())  # 分时横轴用


def to_epoch(d: str, hm: str) -> int:
    """分时时间戳。lightweight-charts 的横轴按 UTC 渲染，
    因此加上本地时区偏移，让 09:30 显示成 09:30 而不是 01:30。"""
    dt = datetime.strptime(d + " " + hm, "%Y-%m-%d %H:%M")
    return int(dt.timestamp()) + _TZ_OFFSET


def api_chart(code: str, mode: str = "day", date: str = ""):
    code = feed.norm(code)
    if mode == "five":
        k = feed.sina_min_kline(code, 1, 1600)
        if k.empty:
            return {"mode": "five", "candles": [], "volume": [], "lines": []}
        k["d"] = k["日期"].dt.strftime("%Y-%m-%d")
        days = sorted(k["d"].unique())[-5:]
        k = k[k["d"].isin(days)]
        pts, vol, avg = [], [], []
        for day, g in k.groupby("d"):
            cum_amt = 0.0
            cum_vol = 0.0
            for _, r in g.iterrows():
                t = to_epoch(day, r["日期"].strftime("%H:%M"))
                pts.append({"time": t, "value": round(float(r["收盘"]), 2)})
                vol.append({"time": t, "value": float(r["成交量"]),
                            "color": "#f6465d" if r["收盘"] >= r["开盘"] else "#2ebd85"})
                cum_vol += float(r["成交量"])
                cum_amt += float(r["成交量"]) * float(r["收盘"])
                avg.append({"time": t, "value": round(cum_amt / cum_vol, 2) if cum_vol else None})
        return {"mode": "five", "candles": pts, "volume": vol,
                "lines": [{"name": "均价", "color": "#ffd166", "data": [a for a in avg if a["value"]]}],
                "dates": days}
    if mode == "min":
        m = None
        try:
            m = feed.minute(code)
        except Exception:  # noqa: BLE001  腾讯 WAF/超时 → 下面走新浪兜底
            m = None
        if m is None or m.empty:
            # 兜底：新浪 1 分钟（近 6 个交易日，含今日盘中）
            try:
                k = feed.sina_min_kline(code, 1, 1600)
            except Exception:  # noqa: BLE001
                k = None
            if k is not None and not k.empty:
                days = sorted(k["日期"].dt.strftime("%Y-%m-%d").unique())
                use = date if (date and date in days) else days[-1]
                kk = k[k["日期"].dt.strftime("%Y-%m-%d") == use]
                pts, vol, avg, cum, amt = [], [], [], 0.0, 0.0
                for _, rr in kk.iterrows():
                    hm = rr["日期"].strftime("%H:%M")
                    t = to_epoch(use, hm)
                    pts.append({"time": t, "value": round(float(rr["收盘"]), 2)})
                    vol.append({"time": t, "value": float(rr["成交量"]),
                                "color": "#f6465d" if rr["收盘"] >= rr["开盘"] else "#2ebd85"})
                    cum += float(rr["成交量"])
                    amt += float(rr["成交量"]) * float(rr["收盘"])
                    avg.append({"time": t, "value": round(amt / cum, 2) if cum else None})
                return {"mode": "min", "candles": pts, "volume": vol,
                        "lines": [{"name": "均价", "color": "#ffd166",
                                   "data": [a for a in avg if a["value"]]}],
                        "date": use, "prev": prev_close(code, use), "src": "sina"}
            return {"mode": "min", "candles": [], "volume": [], "lines": [],
                    "note": "分时两个源都拿不到（腾讯 WAF + 新浪空）"}
        cur_date = ""
        if not m.empty:
            d0 = m.attrs.get("date", "")
            cur_date = f"{d0[:4]}-{d0[4:6]}-{d0[6:]}" if len(d0) == 8 else ""
        if date and cur_date and date != cur_date:
            # 历史日期：新浪 1 分钟（仅约 6 个交易日）
            k = feed.sina_min_kline(code, 1, 1600)
            if k.empty:
                return {"mode": "min", "candles": [], "volume": [], "lines": [], "note": "该日期分时不可用"}
            k = k[k["日期"].dt.strftime("%Y-%m-%d") == date]
            if k.empty:
                return {"mode": "min", "candles": [], "volume": [], "lines": [],
                        "note": "该日期分时不可用（仅近6个交易日）"}
            pts, vol, avg, cum = [], [], [], 0.0
            amt = 0.0
            for _, r in k.iterrows():
                hm = r["日期"].strftime("%H:%M")
                t = to_epoch(date, hm)
                pts.append({"time": t, "value": round(float(r["收盘"]), 2)})
                vol.append({"time": t, "value": float(r["成交量"]), "color": "#f6465d" if r["收盘"] >= r["开盘"] else "#2ebd85"})
                cum += float(r["成交量"])
                amt += float(r["成交量"]) * float(r["收盘"])
                avg.append({"time": t, "value": round(amt / cum, 2) if cum else None})
            return {"mode": "min", "candles": pts, "volume": vol,
                    "lines": [{"name": "均价", "color": "#ffd166", "data": [a for a in avg if a["value"]]}],
                    "date": date, "prev": prev_close(code, date)}
        if m.empty:
            return {"mode": "min", "candles": [], "volume": [], "lines": []}
        d = cur_date or latest_date()
        pts, vol, avg = [], [], []
        for _, r in m.iterrows():
            t = to_epoch(d, f"{r['时间'][:2]}:{r['时间'][2:]}")
            pts.append({"time": t, "value": round(float(r["价格"]), 2)})
            vol.append({"time": t, "value": float(r["成交量手"]),
                        "color": "#f6465d" if r["价格"] >= (m["价格"].iloc[0]) else "#2ebd85"})
            avg.append({"time": t, "value": round(float(r["均价"]), 2)})
        return {"mode": "min", "candles": pts, "volume": vol,
                "lines": [{"name": "均价", "color": "#ffd166", "data": avg}], "date": d,
                "prev": prev_close(code, d)}
    # 日K（前复权，优先用 bar_qfq，按需抓取）
    import qfq as QF
    con = conn()
    try:
        df = QF.ensure_qfq(con, code)
    finally:
        con.close()
    if df.empty:
        df = pd.DataFrame(q("""
            SELECT date, open, high, low, close, volume FROM bar_daily
            WHERE code=? ORDER BY date DESC LIMIT 500
        """, [code]))
        if not df.empty:                    # 兜底也要按时间升序，否则 K 线画反
            df = df.sort_values("date").reset_index(drop=True)
    if df.empty:
        return {"mode": "day", "candles": [], "volume": [], "lines": []}
    df = df.tail(1200).reset_index(drop=True)
    df["d"] = df["date"].astype(str).str[:10]
    for n in (5, 10, 20, 30):
        df[f"ma{n}"] = df["close"].rolling(n).mean().round(2)
    candles = [{"time": r["d"], "open": float(r["open"]), "high": float(r["high"]),
                "low": float(r["low"]), "close": float(r["close"])} for _, r in df.iterrows()]
    volume = [{"time": r["d"], "value": float(r["volume"]),
               "color": "#f6465d" if r["close"] >= r["open"] else "#2ebd85"} for _, r in df.iterrows()]
    lines = []
    for n, c in [(5, "#ffd166"), (10, "#8ecae6"), (20, "#b388ff"), (30, "#7cf5b0")]:
        lines.append({"name": f"MA{n}", "color": c,
                      "data": [{"time": r["d"], "value": float(r[f"ma{n}"])}
                               for _, r in df.iterrows() if r[f"ma{n}"] == r[f"ma{n}"]]})
    return {"mode": "day", "candles": candles, "volume": volume, "lines": lines}


# ---------------- 2.5 盘中页（引擎状态机 + 时段名额） ----------------
PANEL_WINDOWS = [("W1", "开盘前段", "09:25", "09:40"),
                 ("W2", "早盘中段", "09:40", "11:20"),
                 ("W3", "尾盘", "14:30", "14:50")]
SLOT_PER_WINDOW = 2          # 引擎每模式每时段发 2 个名额，与 signal_engine 保持一致
PANEL_STATES = ["BUY", "NEAR", "ZT", "WEAK", "FAIL", "WATCH"]

_PANEL_ROWS_SQL = """
WITH prev AS (
  SELECT code, close FROM bar_daily
  WHERE date = (SELECT max(date) FROM bar_daily WHERE date < ?)
)
SELECT s.code, s.mode, s.modes, s.state, s.last_price, s.buy_price, s.trigger_price,
       s.low_price, s.m_score, s.reason,
       strftime('%H:%M:%S', s.first_seen) AS t_seen,
       strftime('%H:%M:%S', s.last_update) AS t_upd,
       coalesce(nullif(trim(m.name), ''), s.code) AS name, p.close AS prev_close
FROM intraday_signal s
LEFT JOIN stk_meta m ON m.code = s.code
LEFT JOIN prev p ON p.code = s.code
WHERE s.date = ?
ORDER BY CASE s.state WHEN 'BUY' THEN 0 WHEN 'NEAR' THEN 1 WHEN 'ZT' THEN 2
                      WHEN 'WEAK' THEN 3 WHEN 'FAIL' THEN 4 ELSE 5 END,
         coalesce(s.m_score, 0) DESC
"""

_PANEL_SLOTS_SQL = """
WITH prev AS (
  SELECT code, close FROM bar_daily
  WHERE date = (SELECT max(date) FROM bar_daily WHERE date < ?)
)
SELECT p.mode, p.slot_window, p.code, coalesce(nullif(trim(p.name),''), p.code) AS name,
       p.price AS rec_price, p.reason AS rec_reason,
       strftime('%H:%M:%S', p.created_at) AS rec_time,
       i.state AS now_state, i.last_price AS now_price, i.m_score AS m_score,
       pr.close AS prev_close
FROM slot_pick p
LEFT JOIN intraday_signal i ON i.code = p.code AND i.date = p.date AND i.mode = p.mode
LEFT JOIN prev pr ON pr.code = p.code
WHERE p.date = ?
ORDER BY p.slot_window, p.mode, p.created_at
"""


def _age_sec(hms: str):
    """'HH:MM:SS' → 距今秒数；解析失败返回 None"""
    try:
        t = datetime.strptime(str(hms), "%H:%M:%S")
        n = datetime.now()
        return max(0, int((n - n.replace(hour=t.hour, minute=t.minute,
                                         second=t.second, microsecond=0)).total_seconds()))
    except Exception:  # noqa: BLE001
        return None


def api_panel():
    """盘中页：引擎心跳 + 状态计数 + 时段名额（发放时依据 vs 当前状态）+ 明细"""
    con = conn()
    try:
        today = str(datetime.now().date())
        hm = datetime.now().strftime("%H:%M")
        try:
            row = con.execute("SELECT max(date) FROM intraday_signal").fetchone()
        except Exception:  # noqa: BLE001
            row = None
        d = str(row[0])[:10] if row and row[0] else today
        is_live = _is_live_now(con, today, hm)

        rows = []
        try:
            df = con.execute(_PANEL_ROWS_SQL, [today, d]).df()
        except Exception:  # noqa: BLE001
            df = None
        if df is not None:
            for _, r in df.iterrows():
                prev = _num(r["prev_close"])
                last = _num(r["last_price"])
                pct = round((last / prev - 1) * 100, 2) if prev and last else None
                rows.append({
                    "code": r["code"], "name": r["name"], "mode": r["mode"],
                    "modes": r["modes"], "state": r["state"],
                    "price": round(last, 2) if last else None, "pct": pct,
                    "m_score": _num(r["m_score"]), "buy_price": _num(r["buy_price"]),
                    "trigger_price": _num(r["trigger_price"]), "low": _num(r["low_price"]),
                    "first_seen": r["t_seen"] or "", "updated": r["t_upd"] or "",
                    "reason": r["reason"] or "",
                    "age": _age_sec(r["t_upd"]),
                })

        counts = {k: 0 for k in PANEL_STATES}
        for r in rows:
            if r["state"] in counts:
                counts[r["state"]] += 1

        slots = []
        try:
            sdf = con.execute(_PANEL_SLOTS_SQL, [today, today]).df()
        except Exception:  # noqa: BLE001
            sdf = None
        if sdf is not None:
            for _, r in sdf.iterrows():
                prev = _num(r["prev_close"])
                now_px = _num(r["now_price"])
                slots.append({
                    "mode": r["mode"], "window": r["slot_window"], "code": r["code"],
                    "name": r["name"], "rec_price": _num(r["rec_price"]),
                    "rec_reason": r["rec_reason"] or "", "rec_time": r["rec_time"] or "",
                    "now_state": r["now_state"], "now_price": round(now_px, 2) if now_px else None,
                    "now_pct": (round((now_px / prev - 1) * 100, 2) if now_px and prev else None),
                    "m_score": _num(r["m_score"]),
                })

        # 时段进度：每个时段每种模式 2 个名额
        filled = {}
        for s in slots:
            filled[(s["window"], s["mode"])] = filled.get((s["window"], s["mode"]), 0) + 1
        windows = []
        for key, label, t0, t1 in PANEL_WINDOWS:
            cur = (t0 <= hm <= t1) and is_live
            modes_done = {m: filled.get((key, m), 0) for m in sorted({s["mode"] for s in slots}
                                                                    | set("ABCEFGHI"))}
            windows.append({"key": key, "label": label, "from": t0, "to": t1, "current": cur,
                            "per_mode": SLOT_PER_WINDOW, "modes": modes_done})
        cur_w = next((w["key"] for w in windows if w["current"]), "")

        # 引擎心跳
        engine = {"last": "", "age": None, "alive": False, "quote_ts": "", "quote_age": None}
        try:
            lb = con.execute("SELECT max(last_update) FROM intraday_signal WHERE date=?",
                             [today]).fetchone()
            last_ts = lb[0] if lb else None
        except Exception:  # noqa: BLE001
            last_ts = None
        if last_ts is not None:
            engine["last"] = str(last_ts)[11:19]
            engine["age"] = _age_sec(engine["last"])
            engine["alive"] = engine["age"] is not None and engine["age"] <= 120
        try:
            qt = con.execute("SELECT max(updated_at) FROM live_quote WHERE date=?",
                             [today]).fetchone()
            q_ts = qt[0] if qt else None
            if q_ts is not None:
                engine["quote_ts"] = str(q_ts)[11:19]
                engine["quote_age"] = _age_sec(engine["quote_ts"])
        except Exception:  # noqa: BLE001
            pass

        return {"date": d, "today": today, "now": datetime.now().strftime("%H:%M:%S"),
                "session": ("live" if is_live else ("post" if hm > SESSION_CLOSE else "pre")),
                "engine": engine, "counts": counts, "rows": rows,
                "slots": slots, "windows": windows, "current_window": cur_w}
    finally:
        con.close()



def api_engine_restart():
    """重启盘中引擎（不用关 App）：杀掉 signal_engine.py 后由 ensure_watch 拉起"""
    import subprocess
    import time
    killed, err = [], ""
    try:
        import psutil
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"psutil 不可用：{type(e).__name__}"}
    try:
        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
            except Exception:  # noqa: BLE001
                continue
            if "signal_engine.py" in cmd:
                try:
                    p.terminate()
                    killed.append(p.info["pid"])
                except Exception as e:  # noqa: BLE001
                    err = f"终止 {p.info['pid']} 失败：{type(e).__name__}"
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:80]}"}
    # 等旧进程真正退出（最多 6 秒），否则互斥体还在，新引擎会自己退出
    for _ in range(24):
        try:
            alive = any("signal_engine.py" in " ".join(p.info.get("cmdline") or [])
                        for p in psutil.process_iter(["pid", "cmdline"]))
        except Exception:  # noqa: BLE001
            alive = False
        if not alive:
            break
        time.sleep(0.25)
    started = False
    try:
        py = sys.executable
        if not py or not os.path.exists(py):
            py = os.path.join(os.environ.get("CONDA_PREFIX") or "", "python.exe")
        subprocess.Popen([py, os.path.join(BASE, "scripts", "ensure_watch.py"), "--force"],
                         cwd=BASE, creationflags=0x00000008)
        started = True
    except Exception as e:  # noqa: BLE001
        err = f"拉起失败：{type(e).__name__}: {str(e)[:80]}"
    return {"ok": started, "killed": killed, "started": started, "error": err,
            "ts": datetime.now().strftime("%H:%M:%S")}



# ---------------- 2.6 收盘复盘：当天每条依据事后成不成功 ----------------
_REVIEW_SQL = """
SELECT s.code, coalesce(nullif(trim(m.name),''), s.code) AS name,
       s.mode, s.modes, s.state, s.buy_price, s.trigger_price,
       strftime('%H:%M:%S', s.first_seen) AS t_seen,
       strftime('%H:%M:%S', s.last_update) AS t_upd,
       b.open, b.high, b.low, b.close, b.pct,
       (SELECT b2.close FROM bar_daily b2 WHERE b2.code=s.code AND b2.date<b.date
        ORDER BY b2.date DESC LIMIT 1) AS prev_close
FROM intraday_signal s
LEFT JOIN stk_meta m ON m.code = s.code
LEFT JOIN bar_daily b ON b.code = s.code AND b.date = s.date
WHERE s.date = ?
ORDER BY CASE s.state WHEN 'BUY' THEN 0 WHEN 'ZT' THEN 1 WHEN 'NEAR' THEN 2
                      WHEN 'WATCH' THEN 3 WHEN 'WEAK' THEN 4 ELSE 5 END,
         b.pct DESC NULLS LAST
"""

_SLOT_REVIEW_SQL = """
SELECT p.slot_window AS win, p.mode, p.code, coalesce(nullif(trim(p.name),''), p.code) AS name,
       p.price AS rec_price, p.reason AS rec_reason,
       strftime('%H:%M:%S', p.created_at) AS rec_time,
       b.close, b.pct, b.high, b.low,
       (SELECT b2.close FROM bar_daily b2 WHERE b2.code=p.code AND b2.date<p.date
        ORDER BY b2.date DESC LIMIT 1) AS prev_close
FROM slot_pick p
LEFT JOIN bar_daily b ON b.code = p.code AND b.date = p.date
WHERE p.date = ?
ORDER BY p.slot_window, p.mode, p.created_at
"""


def _verdict(state: str, buy_price, rec_price, close, pct):
    """给一条依据判成功/失败。返回 (结论标签, 说明)"""
    if close is None:
        return ("未入库", "当日 K 线还没入库，等 15:35 后再看")
    chg = None
    base = _num(buy_price) or _num(rec_price)
    if base and close:
        chg = round((close / base - 1) * 100, 2)
    if state == "ZT":
        return ("成功·封板", "当日封涨停，买点依据成立（但封板买不到）")
    if state == "BUY":
        if chg is None:
            return ("待判", "没有买入价，无法计算")
        return (("成功" if chg > 0 else "失败"), f"买入价 {base:.2f} → 收盘 {close:.2f}（{chg:+.2f}%）")
    if state == "NEAR":
        return (("成功·转买点" if pct and pct > 0 else "未成"),
                f"只到接近买点，当日收 {close:.2f}（{pct:+.2f}%）")
    if state == "WATCH":
        return ("观察", f"全程未到买点，当日收 {close:.2f}（{pct:+.2f}%）")
    if state in ("WEAK", "FAIL"):
        return ("失败", f"走弱/失效，当日收 {close:.2f}（{pct:+.2f}%）")
    return ("-", "")


def api_day_review(date: str = ""):
    """收盘复盘：当天引擎所有信号 + 时段名额，给「依据 → 结果 → 成不成功」"""
    con = conn()
    try:
        if not date:
            # 优先用「有引擎信号的那天」，其次才是库内最新 K 线日
            try:
                r0 = con.execute("SELECT max(date) FROM intraday_signal").fetchone()
                d0 = str(r0[0])[:10] if r0 and r0[0] else ""
            except Exception:  # noqa: BLE001
                d0 = ""
            if d0 and d0 >= str(datetime.now().date()):
                date = d0
            else:
                row = con.execute("SELECT max(date) FROM bar_daily").fetchone()
                date = d0 or (str(row[0])[:10] if row and row[0] else str(datetime.now().date()))
        try:
            df = con.execute(_REVIEW_SQL, [date]).df()
        except Exception:  # noqa: BLE001
            df = None
        rows = []
        if df is not None:
            for _, r in df.iterrows():
                v, why = _verdict(r["state"], r["buy_price"], None, _num(r["close"]),
                                  _num(r["pct"]))
                rows.append({
                    "code": r["code"], "name": r["name"], "mode": r["mode"],
                    "modes": r["modes"], "state": r["state"],
                    "buy_price": _num(r["buy_price"]), "seen": r["t_seen"] or "",
                    "upd": r["t_upd"] or "", "close": _num(r["close"]),
                    "pct": _num(r["pct"]), "high": _num(r["high"]), "low": _num(r["low"]),
                    "verdict": v, "why": why,
                })
        slots = []
        try:
            sdf = con.execute(_SLOT_REVIEW_SQL, [date]).df()
        except Exception:  # noqa: BLE001
            sdf = None
        if sdf is not None:
            for _, r in sdf.iterrows():
                rec, close = _num(r["rec_price"]), _num(r["close"])
                chg = round((close / rec - 1) * 100, 2) if rec and close else None
                v, why = _verdict("BUY", rec, rec, close, _num(r["pct"]))
                slots.append({
                    "window": r["win"], "mode": r["mode"], "code": r["code"],
                    "name": r["name"], "rec_price": rec, "rec_time": r["rec_time"] or "",
                    "rec_reason": r["rec_reason"] or "", "close": close,
                    "pct": _num(r["pct"]), "ret": chg,
                    "verdict": ("成功" if chg and chg > 0 else "失败") if chg is not None else "未入库",
                    "why": why,
                })
        # 汇总
        stat = {}
        for r in rows:
            k = r["verdict"].split("·")[0]
            stat[k] = stat.get(k, 0) + 1
        n_slot_ok = sum(1 for s in slots if s["verdict"] == "成功")
        return {"date": date, "rows": rows, "slots": slots,
                "stat": stat, "slot_ok": n_slot_ok, "slot_n": len(slots),
                "done": bool(rows) and all(r["close"] is not None for r in rows)}
    finally:
        con.close()



def api_intraday(limit: int = 20):
    """盘中信号（引擎实时写入 intraday_signal），供 App 与扫描结果并列展示"""
    con = conn()
    try:
        row = con.execute("SELECT max(date) FROM intraday_signal").fetchone()
        if not row or not row[0]:
            return {"date": None, "rows": []}
        d = str(row[0])[:10]
        df = con.execute("""
            SELECT s.code, s.mode, s.modes, s.state, s.last_price, s.buy_price,
                   s.reason, s.last_update, m.name,
                   (SELECT b2.close FROM bar_daily b2
                    WHERE b2.code = s.code AND b2.date < s.date
                    ORDER BY b2.date DESC LIMIT 1) AS prev_close
            FROM intraday_signal s
            LEFT JOIN stk_meta m ON s.code = m.code
            WHERE s.date = ? AND s.state IN ('BUY','NEAR','ZT','WEAK','FAIL')
            ORDER BY CASE s.state WHEN 'BUY' THEN 0 WHEN 'NEAR' THEN 1
                                  WHEN 'ZT' THEN 2 WHEN 'WEAK' THEN 3 ELSE 4 END,
                     s.last_update DESC
            LIMIT ?
        """, [d, limit]).df()
        out = []
        for _, r in df.iterrows():
            prev = _num(r["prev_close"])
            last = _num(r["last_price"])
            pct = round((last / prev - 1) * 100, 2) if prev and last else None
            out.append({
                "code": r["code"], "name": r.get("name") or r["code"][2:],
                "mode": r["mode"], "modes": r["modes"], "state": r["state"],
                "price": round(last, 2) if last else None, "pct": pct,
                "reason": r["reason"],
                "time": str(r["last_update"])[11:19] if r["last_update"] is not None else "",
            })
        return {"date": d, "rows": out}
    finally:
        con.close()


def api_track_dates():
    rows = q("SELECT DISTINCT signal_date d FROM signals ORDER BY d DESC")
    return [{"value": str(r["d"])[:10], "label": str(r["d"])[:10]} for r in rows]


def api_track(date: str):
    con = conn()
    try:
        sig = con.execute("""
            SELECT s.code, s.name, s.strategy, s.score,
                   b.close AS base_close
            FROM signals s LEFT JOIN bar_daily b ON s.code=b.code AND b.date=?
            WHERE s.signal_date=?
        """, [date, date]).df()
        if sig.empty:
            return {"date": date, "rows": [], "days": 0}
        out = []
        for _, r in sig.iterrows():
            fwd = con.execute("""
                SELECT close FROM bar_daily WHERE code=? AND date>?
                ORDER BY date LIMIT 5
            """, [r["code"], date]).df()
            base = _num(r["base_close"])
            daily, prev = [], base
            for _, fr in fwd.iterrows():
                c = _num(fr["close"])
                if prev and c:
                    daily.append(round((c / prev - 1) * 100, 2))
                    prev = c
            max_gain = round((max([_num(x["close"]) for _, x in fwd.iterrows()] or [0]) / base - 1) * 100, 2) if base and len(fwd) else None
            out.append({"code": r["code"], "name": r["name"], "strategy": r["strategy"],
                        "score": round(float(r["score"]), 1),
                        "base": round(base, 2) if base else None,
                        "daily": daily + [None] * (5 - len(daily)),
                        "max_gain": max_gain})
        return {"date": date, "rows": out,
                "days": max((len([x for x in r["daily"] if x is not None]) for r in out), default=0)}
    finally:
        con.close()


# ---------------- 4. 规则 & 改动 ----------------
GROUPS = {
    "交易与开仓": [1, 2, 3, 4, 5, 6, 7, 22],
    "形态与回撤": [8, 9, 10, 11, 12, 21],
    "连板体系": [13, 14],
    "过滤与前视": [19, 23],
    "市场环境": [20],
    "案例与记录": [15, 16, 17, 18],
    "起爆统计": [24],
}
_ID2GROUP = {f"R{n}": g for g, ids in GROUPS.items() for n in ids}


def api_rules():
    p = os.path.join(BASE, "memory", "models.md")
    text = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    parts = re.split(r"\n(?=#{2,3} R\d)", text)
    rules = []
    for part in parts:
        m = re.match(r"#{2,3} (R\d+[^\n]*)", part)
        if m:
            rid = "R" + re.match(r"R(\d+)", m.group(1)).group(1)
            body = part[m.end():].strip()
            rules.append({"id": rid, "title": m.group(1).strip(), "body": body,
                          "group": _ID2GROUP.get(rid, "其他")})
    order = list(GROUPS.keys()) + ["其他"]
    rules.sort(key=lambda r: (order.index(r["group"]), int(r["id"][1:])))
    return {"rules": rules, "groups": order,
            "updated": datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M")}


def api_changes():
    out = []
    p = os.path.join(BASE, "memory", "decisions.md")
    if os.path.exists(p):
        for block in re.split(r"\n(?=## )", open(p, encoding="utf-8").read()):
            m = re.match(r"## ([^\n]+)", block)
            if m and "存储" not in m.group(1):
                out.append({"date": m.group(1)[:16], "text": block.strip(), "src": "decisions"})
    p2 = os.path.join(BASE, "memory", "journal.md")
    if os.path.exists(p2):
        for block in re.split(r"\n(?=## )", open(p2, encoding="utf-8").read()):
            if any(k in block for k in ("规则", "R19", "R24", "新增", "修正", "调整")):
                m = re.match(r"## ([^\n]+)", block)
                if m:
                    out.append({"date": m.group(1)[:16], "text": block.strip()[:800], "src": "journal"})
    out.sort(key=lambda x: x["date"], reverse=True)
    return out[:40]


# ---------------- 5. 个股基本信息 ----------------
def api_stock(code: str):
    code = feed.norm(code)
    qq = feed.quote([code])
    quote = qq.iloc[0].to_dict() if not qq.empty else {}
    lv5 = feed.quote5(code)
    lhb = q("""SELECT date, net_buy, explain FROM lhb WHERE code=?
               ORDER BY date DESC LIMIT 6""", [code])
    return {"code": code, "quote": quote, "lv5": lv5, "lhb": lhb}


def api_min_dates(code: str):
    code = feed.norm(code)
    k = feed.sina_min_kline(code, 1, 1600)
    if k.empty:
        return {"dates": []}
    k["d"] = k["日期"].dt.strftime("%Y-%m-%d")
    return {"dates": sorted(k["d"].unique())[-6:]}


def api_env():
    """环境：板块温度 + 跷跷板 + 金融领先"""
    import env_monitor as EM
    con = conn()
    try:
        return EM.report(con)
    finally:
        con.close()


def api_status():
    """数据状态：页面顶部条用。数据水位 + 未接入模块 + 守卫体检时间。"""
    con = conn()
    try:
        def one(sql: str):
            try:
                return con.execute(sql).fetchone()[0]
            except Exception:  # noqa: BLE001
                return None

        bar = one("SELECT max(date) FROM bar_daily")
        zt = one("SELECT max(date) FROM zt_derived")
        sig = one("SELECT max(signal_date) FROM signals")
        bars = one("SELECT count(*) FROM bar_daily WHERE date=(SELECT max(date) FROM bar_daily)")
        tables = {t: one(f"SELECT count(*) FROM {t}") for t in ("ann", "news", "board_daily", "concept_member")}
    finally:
        con.close()

    st = {}
    try:
        with open(os.path.join(BASE, "db", "data_status.json"), encoding="utf-8") as f:
            st = json.load(f)
    except Exception:  # noqa: BLE001
        pass
    return {"bar": str(bar) if bar else "", "zt": str(zt) if zt else "",
            "sig": str(sig) if sig else "", "bars": bars, "tables": tables,
            "checked_at": st.get("checked_at", "")}


def api_summary(date: str = ""):
    """当日复盘摘要（纯文本）：给「复制提问」用，不调用任何模型。"""
    date = date or latest_date()
    con = conn()
    try:
        def q(sql, args=None):
            try:
                return con.execute(sql, args or []).fetchall()
            except Exception:  # noqa: BLE001
                return []

        md = q("SELECT up_n,down_n,flat_n,zt_n,dt_n,max_lbc,median_pct FROM market_daily WHERE date=?", [date])
        sig = q("SELECT strategy, count(*) FROM signals WHERE signal_date=? GROUP BY 1 ORDER BY 2 DESC", [date])
        rev = q("SELECT count(*), sum(CASE WHEN verdict LIKE '成功%' THEN 1 ELSE 0 END) FROM signal_review WHERE check_date=?", [date])
    finally:
        con.close()

    lines = [f"【数据摘要】{date}（来源：本地 DuckDB，公开行情接口）"]
    if md:
        u, d, f, z, dt, lb, med = md[0]
        lines.append(f"- 市场：上涨 {u} / 下跌 {d} / 平盘 {f} / 涨停 {z} / 跌停 {dt} / 最高连板 {lb} / 中位涨幅 {med}%")
    else:
        lines.append("- 市场：暂无数据")
    if sig:
        total = sum(n for _, n in sig)
        lines.append("- 候选：" + "、".join(f"{s.split('_')[0]} 类 {n} 只" for s, n in sig) + f"（共 {total} 条）")
    else:
        lines.append("- 候选：暂无")
    if rev and rev[0][0]:
        lines.append(f"- 复盘：已核对 {rev[0][0]} 条，其中成功 {rev[0][1] or 0} 条")
    else:
        lines.append("- 复盘：暂无核对记录")
    lines.append("- 数据缺口：公告 / 新闻 / 板块日线 未接入" if date else "")
    return {"date": date, "text": "\n".join(x for x in lines if x)}


ROUTES = {
    "/api/today": lambda p: api_today(p.get("date", [""])[0]),
    "/api/track": lambda p: api_track(p["date"][0]) if p.get("date") else api_track_dates(),
    "/api/intraday": lambda p: api_intraday(int(p.get("limit", ["20"])[0])),
    "/api/panel": lambda p: api_panel(),
    "/api/day_review": lambda p: api_day_review(p.get("date", [""])[0]),
    "/api/engine/restart": lambda p: api_engine_restart(),
    "/api/rules": lambda p: api_rules(),
    "/api/changes": lambda p: api_changes(),
    "/api/stock": lambda p: api_stock(p.get("code", [""])[0]),
    "/api/board": lambda p: api_board(p.get("view", ["dynamic"])[0], p.get("date", [""])[0]),
    "/api/chart": lambda p: api_chart(p.get("code", [""])[0], p.get("mode", ["day"])[0],
                                      p.get("date", [""])[0]),
    "/api/min_dates": lambda p: api_min_dates(p.get("code", [""])[0]),
    "/api/env": lambda p: api_env(),
    "/api/status": lambda p: api_status(),
    "/api/summary": lambda p: api_summary(p.get("date", [""])[0]),
}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            b = json.dumps(clean(body), ensure_ascii=False, default=str, allow_nan=False).encode("utf-8")
        else:
            b = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = urlparse(self.path)
        if p.path == "/":
            f = os.path.join(BASE, "app", "index.html")
            return self._send(200, open(f, encoding="utf-8").read(), "text/html; charset=utf-8")
        if p.path.startswith("/static/"):
            f = os.path.join(BASE, "app", p.path.lstrip("/"))
            if os.path.exists(f):
                ct = mimetypes.guess_type(f)[0] or "application/octet-stream"
                if ct.startswith("text/") or ct in ("application/javascript", "application/json"):
                    ct += "; charset=utf-8"
                return self._send(200, open(f, "rb").read(), ct)
            return self._send(404, {"error": "not found"})
        fn = ROUTES.get(p.path)
        if not fn:
            return self._send(404, {"error": "not found"})
        try:
            return self._send(200, fn(parse_qs(p.query)))
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})


def serve(port=8800):
    print(f"App: http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8800)
    serve(ap.parse_args().port)
