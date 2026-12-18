# -*- coding: utf-8 -*-
"""
A股行情数据层（沪深京）—— v2
数据源分工：
  实时快照       腾讯 qt.gtimg.cn（批量60只/次，无限流）
  当日分时       腾讯 ifzq（0930起，含盘后定价）+ 东财 trends2（含0915集合竞价）
  分钟K历史      新浪（1/5/15/30/60分钟，最多约1600根≈6个交易日）
  日/周/月K      腾讯 fqkline（前复权最多800根）+ 新浪（不复权1023根）+ 东财（全历史）
  全市场快照     东财 clist（curl_cffi 绕 WAF）
  板块/概念+成分  东财 clist（fs=m:90+t:2 / t:3 / b:BKxxxx）
  涨停/跌停池     东财 push2ex
  龙虎榜/数据中心  东财 datacenter-web
  公告           东财 np-anotice
  资讯/快讯       东财 search-api + newsapi
  行业涨幅榜(备用) 同花顺 HTML + 新浪 newSinaHy

限流策略：东财全部走 curl_cffi（requests 的 TLS 指纹会被 WAF 断连），
         并保持 ≥1.2s 间隔，连续失败熔断 5 分钟。
"""
from __future__ import annotations

import json
import os
import re
import time
import random
import urllib.parse
from datetime import datetime, timedelta

import pandas as pd
import requests

try:
    from curl_cffi import requests as cffi_requests
    _HAS_CFFI = True
except Exception:  # pragma: no cover
    cffi_requests = None
    _HAS_CFFI = False

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

from settings import BASE

DATA_DIR = os.path.join(BASE, "data")
OUT_DIR = os.path.join(BASE, "outputs")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(OUT_DIR, exist_ok=True)

_web = requests.Session()
_web.headers.update({"User-Agent": UA, "Accept": "*/*",
                     "Accept-Language": "zh-CN,zh;q=0.9"})

_EM_HEADERS = {"Referer": "https://quote.eastmoney.com/", "Accept": "*/*",
               "Accept-Language": "zh-CN,zh;q=0.9"}
# 东财行情集群：WAF 会随机断连，轮换主机 + 每次新建 TLS 会话
_EM_HOSTS = ["push2delay", "push2", "82.push2", "48.push2", "7.push2"]


class EMDown(RuntimeError):
    pass


def _em_get(url_tpl: str, timeout: int = 15, tries: int = 2):
    """url_tpl 中用 {host} 占位。返回 Response。"""
    last = None
    for host in _EM_HOSTS:
        for attempt in range(tries):
            try:
                s = cffi_requests.Session(impersonate="chrome") if _HAS_CFFI else _web
                r = s.get(url_tpl.format(host=host), headers=_EM_HEADERS, timeout=timeout)
                if r.status_code == 200 and len(r.text) > 20:
                    return r
                last = RuntimeError(f"HTTP {r.status_code}")
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(0.8)
    raise EMDown(str(last))


class EMThrottle:
    """东财限流保护：最小间隔 + 连续失败熔断（熔断期间不请求，避免延长封禁）"""
    def __init__(self, min_interval: float = 1.2, cooldown: int = 300):
        self.min_interval = min_interval
        self.cooldown = cooldown
        self._last = 0.0
        self._blocked_until = 0.0
        self._fails = 0

    def wait(self):
        now = time.time()
        if now < self._blocked_until:
            raise RuntimeError(f"东财熔断中，剩余{int(self._blocked_until - now)}秒；改用腾讯/新浪源")
        gap = now - self._last
        if gap < self.min_interval:
            time.sleep(self.min_interval - gap + random.uniform(0, 0.3))
        self._last = time.time()

    def ok(self):
        self._fails = 0

    def fail(self, exc):
        self._fails += 1
        self._blocked_until = time.time() + self.cooldown
        raise RuntimeError(f"东财请求失败({self._fails})，熔断{self.cooldown}s：{exc}")


EM = EMThrottle()

# ---------------------------------------------------------------- 代码规范化

def norm(code: str) -> str:
    code = str(code).strip().lower()
    if re.match(r"^(sh|sz|bj)\d{6}$", code):
        return code
    code = re.sub(r"\D", "", code).zfill(6)
    if code[0] in "56":
        return "sh" + code
    if code[0] in "489":
        return "bj" + code
    return "sz" + code


def plain(code: str) -> str:
    return norm(code)[2:]


def em_secid(code: str) -> str:
    c = norm(code)
    return {"sh": "1", "sz": "0", "bj": "0"}[c[:2]] + "." + c[2:]


def _with_retry(fn, tries: int = 2, wait: float = 1.5):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(wait * (i + 1))
    raise last

# ---------------------------------------------------------------- 腾讯

_TX_FIELDS = {
    1: "名称", 3: "现价", 4: "昨收", 5: "今开", 6: "成交量手",
    30: "时间", 31: "涨跌", 32: "涨跌幅", 33: "最高", 34: "最低", 36: "成交量",
    37: "成交额万", 38: "换手率", 39: "市盈TTM", 43: "振幅", 44: "流通市值亿",
    45: "总市值亿", 46: "市净率", 47: "涨停价", 48: "跌停价", 49: "量比",
    51: "均价", 50: "委差",
}


def _tx_line(line: str) -> dict:
    body = line.split('"')[1] if '"' in line else ""
    f = body.split("~")
    if len(f) < 50:
        return {}
    d = {"代码": norm(f[2]), "名称": f[1]}
    for idx, col in _TX_FIELDS.items():
        if idx in (1,):
            continue
        v = f[idx] if idx < len(f) else ""
        try:
            d[col] = float(v) if v not in ("", "-") else None
        except ValueError:
            d[col] = v
    return d


def quote(codes, batch: int = 60) -> pd.DataFrame:
    """腾讯批量快照（60只/次）。盘中实时，盘后为收盘快照。"""
    codes = [norm(c) for c in codes]
    rows = []
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        r = _with_retry(lambda: _web.get("https://qt.gtimg.cn/q=" + ",".join(chunk), timeout=10))
        r.encoding = "gbk"
        for line in r.text.strip().split(";"):
            line = line.strip()
            if line.startswith("v_"):
                d = _tx_line(line)
                if d:
                    rows.append(d)
        if i + batch < len(codes):
            time.sleep(0.15)
    df = pd.DataFrame(rows)
    if not df.empty:
        df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
        df = df.sort_values("涨跌幅", ascending=False).reset_index(drop=True)
    return df


def index_quote() -> pd.DataFrame:
    return quote(["sh000001", "sz399001", "sz399006", "sh000688",
                  "sz399905", "bj899050", "sh000016", "sh000300"])


def minute(code: str, drop_after_close: bool = True) -> pd.DataFrame:
    """当日 1 分钟分时（腾讯）。列：时间/价格/成交量手(每分钟)/成交额(每分钟)/累计成交量/累计成交额/均价
    attrs['date'] 为数据日期（YYYYMMDD）。盘中每 3~5 秒刷新。"""
    c = norm(code)
    # 2026-11-27 修：web.ifzq 已被腾讯 WAF 拦成 501（返回 HTML），必须用 ifzq
    url = f"https://ifzq.gtimg.cn/appstock/app/minute/query?code={c}"
    js = _with_retry(lambda: _web.get(url, timeout=10)).json()
    node = js.get("data", {}).get(c, {})
    lines = node.get("data", {}).get("data", [])
    date = node.get("data", {}).get("date", "")
    rows = []
    for ln in lines:
        p = ln.split()
        if len(p) < 3:
            continue
        rows.append({"时间": p[0], "价格": float(p[1]),
                     "累计成交量": float(p[2]),
                     "累计成交额": float(p[3]) if len(p) > 3 else None})
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["价格"] = pd.to_numeric(df["价格"], errors="coerce")
    df["累计成交量"] = pd.to_numeric(df["累计成交量"], errors="coerce")
    df["累计成交额"] = pd.to_numeric(df["累计成交额"], errors="coerce")
    # 腾讯返回累计量，差分得到每分钟量；09:30 那根含集合竞价
    df["成交量手"] = df["累计成交量"].diff().fillna(df["累计成交量"])
    if df["累计成交额"].notna().any():
        df["成交额"] = df["累计成交额"].diff().fillna(df["累计成交额"])
    else:
        df["成交额"] = None
    df["均价"] = (df["价格"] * df["成交量手"]).cumsum() / df["成交量手"].cumsum()
    df.attrs.update({"date": date, "code": c})
    if drop_after_close:
        df = df[df["时间"] <= "1500"].reset_index(drop=True)
    return df


def _tx_kline(code: str, period: str = "day", n: int = 320, fq: str = "qfq") -> pd.DataFrame:
    """腾讯K线。指数/不复权走 kline/kline，个股复权走 fqkline。
    注意：web.ifzq.gtimg.cn 会被 WAF 501，改用 ifzq.gtimg.cn。"""
    c = norm(code)
    is_index = bool(re.match(r"^(sh000|sz399|bj899)", c)) or fq == ""
    if is_index:
        url = ("https://ifzq.gtimg.cn/appstock/app/kline/kline?"
               f"param={c},{period},,,{min(n, 800)}")
        key = period
    else:
        key = f"{fq}{period}"
        url = ("https://ifzq.gtimg.cn/appstock/app/fqkline/get?"
               f"param={c},{period},,,{min(n, 800)},{fq}")
    try:
        js = _with_retry(lambda: _web.get(url, timeout=10)).json()
    except Exception:
        # 复权接口被墙时退到不复权
        url = ("https://ifzq.gtimg.cn/appstock/app/kline/kline?"
               f"param={c},{period},,,{min(n, 800)}")
        key = period
        js = _with_retry(lambda: _web.get(url, timeout=10)).json()
    node = js.get("data", {}).get(c, {})
    data = node.get(key) or node.get(period) or []
    rows = []
    for it in data:
        if len(it) < 6:
            continue
        rows.append({"日期": it[0], "开盘": float(it[1]), "收盘": float(it[2]),
                     "最高": float(it[3]), "最低": float(it[4]), "成交量": float(it[5])})
    df = pd.DataFrame(rows)
    if not df.empty:
        df["日期"] = pd.to_datetime(df["日期"])
        df = df.sort_values("日期").reset_index(drop=True)
        df["涨跌幅"] = df["收盘"].pct_change() * 100
    return df


def daily(code: str, n: int = 320, fq: str = "qfq") -> pd.DataFrame:
    df = _tx_kline(code, "day", n, fq)
    # 腾讯对北交所只返回当日 1 根，回退新浪日K（不复权）
    if norm(code).startswith("bj") and len(df) < 5:
        df = sina_daily(code, min(max(n, 60), 1023))
    return df


def weekly(code: str, n: int = 160, fq: str = "qfq") -> pd.DataFrame:
    return _tx_kline(code, "week", n, fq)

# ---------------------------------------------------------------- 新浪

def sina_min_kline(code: str, scale: int = 1, datalen: int = 1023) -> pd.DataFrame:
    """新浪分钟K：scale=1/5/15/30/60/240(日)，datalen 最大约1600"""
    c = norm(code)
    url = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?"
           f"symbol={c}&scale={scale}&ma=no&datalen={datalen}")
    r = _with_retry(lambda: _web.get(url, timeout=15,
                                     headers={"Referer": "https://finance.sina.com.cn"}))
    try:
        arr = r.json()
    except Exception:
        return pd.DataFrame()
    if not arr:
        return pd.DataFrame()
    df = pd.DataFrame(arr).rename(columns={"day": "日期", "open": "开盘", "high": "最高",
                                           "low": "最低", "close": "收盘", "volume": "成交量"})
    for c2 in ["开盘", "最高", "最低", "收盘", "成交量"]:
        df[c2] = pd.to_numeric(df[c2], errors="coerce")
    df["日期"] = pd.to_datetime(df["日期"])
    return df


def sina_daily(code: str, datalen: int = 1023) -> pd.DataFrame:
    return sina_min_kline(code, scale=240, datalen=datalen)


def _sina_list(url: str) -> list:
    r = _with_retry(lambda: _web.get(url, timeout=20,
                                     headers={"Referer": "https://finance.sina.com.cn"}))
    try:
        return r.json() or []
    except Exception:
        return []


def sina_boards(kind: str = "hy") -> pd.DataFrame:
    """新浪行业(49)/概念(172)板块榜。返回 名称/涨跌幅/净额/领涨股"""
    url = ("https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php" if kind == "hy"
           else "https://vip.stock.finance.sina.com.cn/q/view/newFLJK.php?param=class")
    r = _with_retry(lambda: _web.get(url, timeout=15))
    r.encoding = "gbk"
    m = re.search(r"=\s*(\{.*\})", r.text, re.S)
    js = json.loads(m.group(1)) if m else {}
    rows = []
    for node, s in js.items():
        p = s.split(",")
        if len(p) < 13:
            continue
        rows.append({
            "板块代码": node, "板块名称": p[1], "成分数": p[2],
            "涨跌幅": float(p[5]) if p[5] not in ("", "-") else None,
            "成交量": float(p[6] or 0), "成交额": float(p[7] or 0),
            "领涨股代码": norm(p[8]), "领涨股涨幅": float(p[9] or 0),
            "领涨股名称": p[12],
        })
    return pd.DataFrame(rows).sort_values("涨跌幅", ascending=False).reset_index(drop=True)


def sina_board_members(node: str, max_pages: int = 6) -> pd.DataFrame:
    """新浪板块成分股（node 如 new_cmyl / gn_jght；hs_a 需 60 页）"""
    rows = []
    for page in range(1, max_pages + 1):
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               f"Market_Center.getHQNodeData?page={page}&num=100&sort=changepercent"
               f"&asc=0&node={node}&symbol=&_s_r_a=page")
        arr = _sina_list(url)
        if not arr:
            break
        for it in arr:
            rows.append({
                "代码": norm(it["code"]), "名称": it["name"],
                "现价": float(it["trade"] or 0), "涨跌幅": float(it["changepercent"] or 0),
                "成交额": float(it["amount"] or 0), "换手率": float(it["turnoverratio"] or 0),
                "流通市值": float(it["nmc"] or 0),
            })
        if len(arr) < 100:
            break
        time.sleep(0.2)
    return pd.DataFrame(rows)


def snapshot_all_sina() -> pd.DataFrame:
    """全A实时快照（新浪分页，约56页，15~30秒）"""
    return sina_board_members("hs_a", max_pages=60)

# ---------------------------------------------------------------- 东财（curl_cffi）
# 东财行情集群有 IP 级限流 + TLS 指纹封锁。稳定做法：
#   1) 轮换 *_push2* 主机；2) 单次 pz=600 取全量，减少请求数；3) 结果落盘缓存。

CACHE_DIR = os.path.join(DATA_DIR, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)


def _cache_path(key: str) -> str:
    return os.path.join(CACHE_DIR, re.sub(r"[^\w\-]", "_", key) + ".csv")


def _load_cache(key: str, ttl: float):
    p = _cache_path(key)
    if not os.path.exists(p) or time.time() - os.path.getmtime(p) > ttl:
        return None
    try:
        return pd.read_csv(p, dtype={"代码": str, "板块代码": str})
    except Exception:
        return None


def _save_cache(key: str, df):
    if df is not None and not df.empty:
        df.to_csv(_cache_path(key), index=False, encoding="utf-8-sig")


def _em_json(path_q: str) -> dict:
    """path_q 形如 /api/qt/clist/get?...；自动轮换 host"""
    EM.wait()
    r = _em_get("https://{host}.eastmoney.com" + path_q)
    EM.ok()
    return r.json()


def spot_all_em(ttl: float = 20) -> pd.DataFrame:
    """全A快照（东财，含主力净流入/量比/涨速）。盘后缓存20分钟。

    东财单页上限 100 条，必须翻页；否则只拿到按涨幅排序的前 100 只。
    """
    cached = _load_cache("spot_all_em", ttl)
    if cached is not None:
        return cached
    fs = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
    fields = "f2,f3,f4,f5,f6,f8,f10,f12,f14,f15,f16,f17,f18,f20,f21,f22,f62,f100,f184"
    diff = []
    total = None
    for pn in range(1, 61):  # 最多 60 页 × 100 = 6,000 只
        js = _em_json(f"/api/qt/clist/get?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2"
                      f"&fid=f3&fs={fs}&fields={fields}")
        data = js.get("data") or {}
        part = data.get("diff") or []
        if total is None:
            total = data.get("total")
        if not part:
            break
        diff.extend(part)
        if total and len(diff) >= int(total):
            break
    rows = [{
        "代码": norm(d.get("f12", "")), "名称": d.get("f14"),
        "现价": d.get("f2"), "涨跌幅": d.get("f3"), "涨跌": d.get("f4"),
        "成交量": d.get("f5"), "成交额": d.get("f6"), "换手率": d.get("f8"),
        "量比": d.get("f10"), "最高": d.get("f15"), "最低": d.get("f16"),
        "今开": d.get("f17"), "昨收": d.get("f18"),
        "总市值": d.get("f20"), "流通市值": d.get("f21"),
        "涨速": d.get("f22"), "主力净流入": d.get("f62"),
        "所属行业": d.get("f100"),
    } for d in diff]
    df = pd.DataFrame(rows)
    if len(df):
        _save_cache("spot_all_em", df)
    return df


def boards(kind: str = "hy", ttl: float = 60) -> pd.DataFrame:
    """板块榜：hy=行业，gn=概念。优先东财，失败自动降级新浪。
    列：板块代码/板块名称/涨跌幅/主力净流入/上涨家数/下跌家数/领涨股/领涨股涨幅/数据源"""
    key = f"boards_{kind}"
    cached = _load_cache(key, ttl)
    if cached is not None:
        return cached
    try:
        fs = "m:90+t:2" if kind == "hy" else "m:90+t:3"
        diff = []
        for pn in range(1, 8):
            js = _em_json(f"/api/qt/clist/get?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3"
                          f"&fs={fs}&fields=f2,f3,f8,f12,f14,f20,f62,f104,f105,f128,f136")
            part = (js.get("data") or {}).get("diff") or []
            diff += part
            if len(part) < 100:
                break
            time.sleep(0.4)
        rows = [{
            "板块代码": d.get("f12"), "板块名称": d.get("f14"),
            "涨跌幅": d.get("f3"), "总市值": d.get("f20"),
            "主力净流入": d.get("f62"),
            "上涨家数": d.get("f104"), "下跌家数": d.get("f105"),
            "领涨股": d.get("f128"), "领涨股涨幅": d.get("f136"),
            "数据源": "东财",
        } for d in diff]
        df = pd.DataFrame(rows).sort_values("涨跌幅", ascending=False).reset_index(drop=True)
        _save_cache(key, df)
        return df
    except Exception:
        df = sina_boards(kind)
        df["上涨家数"] = None
        df["下跌家数"] = None
        df["主力净流入"] = None
        df["领涨股"] = df["领涨股名称"]
        df["数据源"] = "新浪(降级)"
        return df


def board_members(bk_code: str, ttl: float = 600) -> pd.DataFrame:
    """东财板块成分股，bk_code 形如 BK1090"""
    key = f"members_{bk_code}"
    cached = _load_cache(key, ttl)
    if cached is not None:
        return cached
    js = _em_json(f"/api/qt/clist/get?pn=1&pz=500&po=1&np=1&fltt=2&invt=2&fid=f3"
                  f"&fs=b:{bk_code}&fields=f2,f3,f5,f6,f8,f10,f12,f14,f62")
    diff = (js.get("data") or {}).get("diff") or []
    rows = [{
        "代码": norm(d.get("f12", "")), "名称": d.get("f14"),
        "现价": d.get("f2"), "涨跌幅": d.get("f3"), "成交量": d.get("f5"),
        "成交额": d.get("f6"), "换手率": d.get("f8"), "量比": d.get("f10"),
        "主力净流入": d.get("f62"),
    } for d in diff]
    df = pd.DataFrame(rows)
    _save_cache(key, df)
    return df


def trends2(code: str, ndays: int = 1) -> pd.DataFrame:
    """东财分时（含09:15集合竞价）。列：时间/开盘/收盘/最高/最低/成交量/成交额/均价"""
    secid = em_secid(code)
    js = _em_json("/api/qt/stock/trends2/get?"
                  f"secid={secid}&fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13"
                  "&fields2=f51,f52,f53,f54,f55,f56,f57,f58&iscr=0&ndays=" + str(ndays))
    tr = ((js.get("data") or {}).get("trends") or [])
    rows = []
    for s in tr:
        p = s.split(",")
        rows.append({"时间": p[0], "开盘": float(p[1]), "收盘": float(p[2]),
                     "最高": float(p[3]), "最低": float(p[4]),
                     "成交量": float(p[5]), "成交额": float(p[6]),
                     "均价": float(p[7]) if p[7] not in ("", "-") else None})
    df = pd.DataFrame(rows)
    if not df.empty:
        df["时间"] = pd.to_datetime(df["时间"])
    return df


def limit_up(date: str = "") -> pd.DataFrame:
    if not date:
        date = latest_trade_date().strftime("%Y%m%d")
    url = ("https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
           f"&dpt=wz.ztzt&Pageindex=0&pagesize=500&sort=fbt%3Aasc&date={date}")
    js = _with_retry(lambda: _web.get(url, timeout=12).json())
    pool = ((js.get("data") or {}).get("pool") or [])
    rows = [{
        "代码": norm(d["c"]), "名称": d["n"], "现价": d["p"] / 1000,
        "涨跌幅": d["zdp"], "成交额": d["amount"], "流通市值": d["ltsz"],
        "换手率": d["hs"], "连板数": d["lbc"], "首封时间": d["fbt"],
        "最后封板时间": d["lbt"], "封单额": d["fund"],
        "所属行业": d.get("hybk", ""),
    } for d in pool]
    return pd.DataFrame(rows)


def limit_down(date: str = "") -> pd.DataFrame:
    if not date:
        date = latest_trade_date().strftime("%Y%m%d")
    url = ("https://push2ex.eastmoney.com/getTopicDTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
           f"&dpt=wz.ztzt&Pageindex=0&pagesize=500&sort=fund%3Aasc&date={date}")
    js = _with_retry(lambda: _web.get(url, timeout=12).json())
    pool = ((js.get("data") or {}).get("pool") or [])
    rows = [{
        "代码": norm(d["c"]), "名称": d["n"], "现价": d["p"] / 1000,
        "涨跌幅": d["zdp"], "成交额": d["amount"], "流通市值": d["ltsz"],
        "换手率": d["hs"], "连续跌停": d.get("lbc"), "封单额": d.get("fund"),
    } for d in pool]
    return pd.DataFrame(rows)


def dragon_tiger(date: str = "") -> pd.DataFrame:
    if not date:
        date = latest_trade_date().strftime("%Y-%m-%d")
    url = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
           "reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=ALL"
           f"&filter=(TRADE_DATE%3D%27{date}%27)"
           "&pageNumber=1&pageSize=300&sortColumns=BILLBOARD_NET_AMT&sortTypes=-1"
           "&source=WEB&client=WEB")
    js = _with_retry(lambda: _web.get(url, timeout=15).json())
    data = ((js.get("result") or {}).get("data") or [])
    rows = [{
        "代码": norm(d.get("SECURITY_CODE", "")), "名称": d.get("SECURITY_NAME_ABBR"),
        "涨跌幅": d.get("CHANGE_RATE"), "龙虎榜净买入": d.get("BILLBOARD_NET_AMT"),
        "龙虎榜买入": d.get("BILLBOARD_BUY_AMT"), "龙虎榜卖出": d.get("BILLBOARD_SELL_AMT"),
        "上榜原因": d.get("EXPLANATION"), "解读": d.get("EXPLAIN"),
    } for d in data]
    return pd.DataFrame(rows)


def notices(code: str, page_size: int = 30) -> pd.DataFrame:
    c = plain(code)
    url = ("https://np-anotice-stock.eastmoney.com/api/security/ann?"
           f"sr=-1&page_size={page_size}&page_index=1&ann_type=A&client_source=web"
           f"&stock_list={c}&f_node=0&s_node=0")
    js = _with_retry(lambda: _web.get(url, timeout=12).json())
    lst = ((js.get("data") or {}).get("list") or [])
    rows = [{
        "代码": c, "名称": (d.get("codes") or [{}])[0].get("short_name", ""),
        "公告时间": d.get("display_time", "")[:16], "标题": d.get("title", ""),
        "类型": "、".join(x.get("column_name", "") for x in d.get("columns", [])),
        "art_code": d.get("art_code"),
    } for d in lst]
    return pd.DataFrame(rows)


def news(keyword: str, page_size: int = 20, sort: str = "time") -> pd.DataFrame:
    param = {"uid": "", "keyword": keyword, "type": ["cmsArticleWebOld"],
             "client": "web", "clientType": "web", "clientVersion": "curr",
             "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": sort,
                                            "pageIndex": 1, "pageSize": page_size}}}
    url = ("https://search-api-web.eastmoney.com/search/jsonp?cb=cb&param="
           + urllib.parse.quote(json.dumps(param, ensure_ascii=False)))
    r = _with_retry(lambda: _web.get(url, timeout=12))
    m = re.search(r"^cb\((.*)\)$", r.text.strip(), re.S)
    js = json.loads(m.group(1)) if m else {}
    items = ((js.get("result") or {}).get("cmsArticleWebOld") or [])
    rows = [{
        "时间": it.get("date"),
        "标题": re.sub(r"</?em>", "", it.get("title", "")),
        "摘要": re.sub(r"</?em>", "", it.get("content", ""))[:200],
        "网址": it.get("url", ""),
    } for it in items]
    return pd.DataFrame(rows)


def fast_news(n: int = 50) -> pd.DataFrame:
    url = f"https://newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_{n}_1_.html"
    r = _with_retry(lambda: _web.get(url, timeout=12))
    m = re.search(r"var ajaxResult=(\{.*\})", r.text, re.S)
    if not m:
        return pd.DataFrame()
    js = json.loads(m.group(1))
    rows = [{
        "时间": it.get("showtime"), "标题": it.get("title"),
        "摘要": re.sub(r"<[^>]+>", "", it.get("digest", ""))[:200],
        "股票": it.get("stock", ""), "网址": it.get("url_w", ""),
    } for it in js.get("LivesList", [])]
    return pd.DataFrame(rows)

# ---------------------------------------------------------------- 交易日

def latest_trade_date(now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    d = now
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    if d.date() == now.date() and (now.hour, now.minute) < (15, 5):
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    return d


def trade_dates(n: int = 20) -> list[str]:
    k = _tx_kline("sh000001", "day", min(n + 30, 800), "")
    return [x.strftime("%Y-%m-%d") for x in k["日期"].tail(n)]


def is_trading_time(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    return (915 <= hm <= 1130) or (1300 <= hm <= 1500)


if __name__ == "__main__":
    pd.set_option("display.width", 200)
    pd.set_option("display.max_columns", 40)
    print("== 指数 =="); print(index_quote()[["名称", "现价", "涨跌幅"]])
    print("\n== 板块(东财概念前5) =="); print(boards("gn").head(5)[["板块名称", "涨跌幅", "主力净流入", "领涨股"]])


def quote5(code: str) -> dict:
    """五档盘口（腾讯单只快照）"""
    c = norm(code)
    r = _with_retry(lambda: _web.get("https://qt.gtimg.cn/q=" + c, timeout=10))
    r.encoding = "gbk"
    line = r.text.strip()
    if '"' not in line:
        return {}
    f = line.split('"')[1].split("~")
    if len(f) < 30:
        return {}
    out = {"name": f[1], "price": float(f[3] or 0), "pct": float(f[32] or 0)}
    for i in range(5):
        out[f"买{i+1}价"] = float(f[9 + i * 2] or 0)
        out[f"买{i+1}量"] = float(f[10 + i * 2] or 0)
        out[f"卖{i+1}价"] = float(f[19 + i * 2] or 0)
        out[f"卖{i+1}量"] = float(f[20 + i * 2] or 0)
    return out
