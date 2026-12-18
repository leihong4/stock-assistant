# -*- coding: utf-8 -*-
"""盘中信号引擎：把「模式匹配」变成「能不能买」的判断

与 watcher.py 的区别：
  watcher  只报客观事件（涨停/急拉/止损），不判断该不该买
  engine   预判买点：模式前提 + 强承接 + 不破均价 + 放量，并管理信号生命周期

状态机（每只票每天一条）
    WATCH → NEAR → BUY → WEAK → FAIL
      WATCH 模式匹配，但眼下没有买点特征
      NEAR  已到买点区域（回踩不破均价/逼近日内高点），等确认
      BUY   买点成立 → 面板飘字（同一天只飘一次）
      WEAK  BUY 后走弱（跌破触发价 -2%，或跌到均价下方且跌幅扩大）
      FAIL  失效（破当日低点或前收 -4%）→ 飘灰字，之后不再提示

冲突规则
  - 同一只票只保留一条记录，模式取优先级最高的（A>G>B>C>F>D>E），全部命中模式记在 modes
  - 掉出模式前 5 不清状态：以 first_seen 为准继续跟踪
  - BUY 一天只触发一次，重复满足条件只更新 last_price

用法
    python signal_engine.py                 # 盘中常驻，30 秒一轮
    python signal_engine.py --once          # 跑一轮（盘后自检）
    python signal_engine.py --seed-only     # 只把今日模式股灌进状态表
"""
from __future__ import annotations

import pandas as pd

import argparse
import json
import os
import sys
import time
from datetime import datetime, date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed   # noqa: E402
import store  # noqa: E402
from scoring import minute_score  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVENT_DIR = os.path.join(BASE, "outputs")

MODE_PRIORITY = ["A", "G", "B", "C", "F", "D", "E"]

DDL = """
CREATE TABLE IF NOT EXISTS intraday_signal (
    date DATE, code VARCHAR, mode VARCHAR, modes VARCHAR,
    state VARCHAR, first_seen TIMESTAMP, buy_time TIMESTAMP,
    buy_price DOUBLE, trigger_price DOUBLE, last_price DOUBLE,
    low_price DOUBLE, last_update TIMESTAMP, reason VARCHAR,
    PRIMARY KEY (date, code)
)
"""


SLOT_DDL = """
CREATE TABLE IF NOT EXISTS slot_pick (
    date DATE, mode VARCHAR, slot_window VARCHAR, code VARCHAR, name VARCHAR,
    price DOUBLE, score DOUBLE, reason VARCHAR, created_at TIMESTAMP,
    PRIMARY KEY (date, mode, slot_window, code)
)
"""

# 三个时段，每段每模式 2 个名额（用户 2026-11-24 定义）
WINDOWS = [("W1", "09:25", "09:40"), ("W2", "09:40", "11:20"), ("W3", "14:30", "14:50")]
SLOT_PER_WINDOW = 2
# 状态表总量上限：补扫修好后一次能命中一百多只，不封顶会把名额和页面都灌爆
MAX_TRACK = 100
# 按模式配额（2026-11-30）：C 类强势日能命中几百只，不分配额会把表灌满
MODE_QUOTA = {"A": 30, "B": 15, "C": 30, "F": 15, "G": 10}


def current_window():
    hm = datetime.now().strftime("%H:%M")
    for w, a, b in WINDOWS:
        if a <= hm < b:
            return w
    return None


def connect():
    con = store.connect()
    con.execute(DDL)
    con.execute(SLOT_DDL)
    try:
        con.execute("ALTER TABLE intraday_signal ADD COLUMN IF NOT EXISTS m_score DOUBLE")
    except Exception:  # noqa: BLE001
        pass
    return con


def seed(con, today: str) -> int:
    """把今日扫描出的模式股 + 持仓灌进状态表（WATCH）"""
    rows = con.execute("""
        SELECT code, list(DISTINCT strategy) AS modes FROM signals
        WHERE signal_date = (SELECT max(signal_date) FROM signals) AND status <> 'closed'
        GROUP BY code
    """).fetchall()
    pos = [r[0] for r in con.execute(
        "SELECT code FROM positions WHERE status='open'").fetchall()]
    n = 0
    for code, modes in rows:
        ms = sorted({str(m).replace("_scan", "") for m in (modes or [])})
        if not ms:
            continue
        main = next((m for m in MODE_PRIORITY if m in ms), ms[0])
        con.execute("""INSERT OR IGNORE INTO intraday_signal
                       (date, code, mode, modes, state, first_seen, last_update, reason)
                       VALUES (?,?,?,?,'WATCH',now(),now(),'模式匹配')""",
                    [today, code, main, ",".join(ms)])
        n += 1
    for code in pos:
        con.execute("""INSERT OR IGNORE INTO intraday_signal
                       (date, code, mode, modes, state, first_seen, last_update, reason)
                       VALUES (?,?,?,?,'WATCH',now(),now(),'持仓')""",
                    [today, code, "POS", "POS"])
        n += 1
    return n


def judge(q, prev_state, buy_price, trigger_price) -> tuple[str, str]:
    """返回 (新状态, 原因)。q 是腾讯快照一行（Series）"""
    price = float(q.get("现价") or 0)
    pct = float(q.get("涨跌幅") or 0)
    avg = float(q.get("均价") or 0)          # 日内均价
    high = float(q.get("最高") or 0)
    prev = float(q.get("昨收") or 0)
    vratio = float(q.get("量比") or 0)
    if price <= 0:
        return prev_state, "无成交"

    # —— 失效优先 ——
    if prev_state in ("BUY", "WEAK"):
        if buy_price and price <= buy_price * 0.98:
            return "FAIL", f"跌破触发价-2%（{price:.2f} < {buy_price*0.98:.2f}）"
        if prev and price <= prev * 0.96:
            return "FAIL", f"跌破前收-4%"
        if avg and price < avg and prev_state == "BUY":
            return "WEAK", f"跌到均价下方（{price:.2f} < 均价{avg:.2f}）"
    # —— 买点判定 ——
    above_avg = avg and price >= avg * 0.998
    near_high = high and price >= high * 0.995
    pullback_ok = high and avg and (high - price) / high <= 0.02
    vol_up = vratio >= 1.2 and pct > 0
    # 排除「急涨慢跌的套牢拉升」
    if avg and price < avg and high and (high - price) / high > 0.03:
        return ("WEAK" if prev_state in ("BUY", "WEAK") else "WATCH"), "冲高回落破均价>3%，套牢拉升嫌疑"
    if vratio > 4 and pct < 3:
        return "WATCH", "放量滞涨，不追"

    hits = [above_avg, near_high, pullback_ok, vol_up]
    if prev_state in ("BUY", "WEAK"):
        return prev_state, "持有中"
    # 涨停/接近涨停：买不到，单独标记，不给 BUY
    zt_px = float(q.get("涨停价") or 0)
    if zt_px and price >= zt_px * 0.998:
        return "ZT", f"封涨停（{price:.2f}），买不到不追"
    # 平盘或下跌不给买点：避免把「不跌」误判成「机会」
    if pct < 0.5:
        return ("NEAR" if sum(bool(h) for h in hits) >= 2 else "WATCH"), "涨幅不足0.5%，不构成买点"
    if sum(bool(h) for h in hits) >= 3:
        why = []
        if above_avg:
            why.append("价在均价上")
        if near_high:
            why.append("贴日内高")
        if pullback_ok:
            why.append("回撤<2%")
        if vol_up:
            why.append(f"放量({vratio:.1f})")
        return "BUY", "；".join(why)
    if sum(bool(h) for h in hits) == 2:
        return "NEAR", "接近买点"
    return "WATCH", "未成型"


_MCACHE: dict = {}          # code -> (ts, ok, note)，分时确认缓存 5 分钟


def confirm_minute(code: str, price: float, ttl: int = 300):
    """分时级确认：价在均价上方 + 均价上方时间占比够 + 尾段没走弱

    快照只能看到"此刻"，分时能看"这一段承接"。只为即将给 BUY 的票调用，
    每轮最多几只，成本可忽略。
    """
    import time as _t
    now = _t.time()
    hit = _MCACHE.get(code)
    if hit and now - hit[0] < ttl:
        return hit[1], hit[2]
    try:
        m = feed.minute(code)
        if m is None or m.empty:
            return True, "无分时数据，按快照放行"
        m = m[m["价格"] > 0]
        if m.empty:
            return True, "无分时数据，按快照放行"
        avg = float(m["均价"].iloc[-1])
        p = float(m["价格"].iloc[-1])
        above = (m["价格"].tail(60) >= m["均价"].tail(60)).mean()
        vol = m["成交量手"].fillna(0)
        recent, earlier = vol.tail(30).sum(), vol.tail(60).head(30).sum()
        ok = (p >= avg * 0.998) and (above >= 0.6) and (recent >= earlier * 0.7)
        note = f"分时价{p:.2f}/均价{avg:.2f}，均价上方{above*100:.0f}%，尾段量比{recent/max(earlier,1):.2f}"
        _MCACHE[code] = (now, ok, note)
        return ok, note
    except Exception as e:  # noqa: BLE001
        return True, f"分时不可用({type(e).__name__})"





LIVE_DDL = """
CREATE TABLE IF NOT EXISTS live_quote (
    date DATE, code VARCHAR, price DOUBLE, pct DOUBLE, amount DOUBLE,
    avg_price DOUBLE, open_price DOUBLE, vol_ratio DOUBLE,
    updated_at TIMESTAMP, PRIMARY KEY (date, code)
)
"""


def persist_live(con, today: str, d) -> int:
    """把全市场快照落库，供板块强度等实时视图使用"""
    if d is None or getattr(d, "empty", True):
        return 0
    try:
        con.execute(LIVE_DDL)
        df = d[["code", "c", "pct", "amt", "均价", "今开", "vol_ratio"]].copy()
        df.columns = ["code", "price", "pct", "amount", "avg_price", "open_price", "vol_ratio"]
        for c in ("avg_price", "open_price", "vol_ratio"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["date"] = today
        df["updated_at"] = pd.Timestamp.now()
        n = store.upsert(con, "live_quote", df, ["date", "code"])
        return n
    except Exception as e:  # noqa: BLE001
        print(f"  实时报价落库失败 {type(e).__name__}: {str(e)[:50]}", flush=True)
        return 0


def full_scan_into(con, today: str, verbose=True) -> int:
    """全市场补扫：把不在状态表里的新机会加进来（WATCH），交给下一轮判断

    2026-11-27：补扫修好后一次能命中一百多只（C 类在强势日尤其多），
    状态表被灌爆会让「时段名额」和页面都失去意义，所以加一个总量上限。
    """
    import intraday_scan as IS
    try:
        res, live = IS.full_scan(con)
    except Exception as e:  # noqa: BLE001
        if verbose:
            print(f"  补扫失败 {type(e).__name__}: {str(e)[:60]}", flush=True)
        return 0
    persist_live(con, today, live)
    del live                         # 2026-11-27 修：原来写的是 del res, live，
    import gc                        # 下面 if res is None 就会 NameError，
    gc.collect()                     # 全市场补扫一帧也没加进状态表（补扫功能整体失效）
    if res is None or res.empty:
        return 0
    known = {r[0] for r in con.execute(
        "SELECT code FROM intraday_signal WHERE date=?", [today]).fetchall()}
    room = MAX_TRACK - len(known)    # 只补到总量上限为止
    if room <= 0:
        if verbose:
            print(f"  盘中补扫命中 {len(res)} 只，但状态表已达上限 {MAX_TRACK}，不再新增", flush=True)
        return 0
    if "pct" in res.columns:
        # 补扫是「发现」机制：按当日涨幅取强势股，不用 C/G 的买点评分排序。
        # 否则「爆天量扣分」会把润和软件这种量比 9.9 的涨停龙头挤在门外（2026-11-27）。
        res = res.sort_values("pct", ascending=False)
    elif "score" in res.columns:
        res = res.sort_values("score", ascending=False)
    # 按模式配额，避免某一类（比如 C）把整张表灌满
    picked = []
    for m, quota in MODE_QUOTA.items():
        sub = res[res["mode"] == m]
        if len(sub):
            picked.append(sub.head(quota))
    if picked:
        res = pd.concat(picked, ignore_index=True)
    added = 0
    for _, r in res.iterrows():
        if added >= room:
            break
        if r["code"] in known:
            continue
        con.execute("""INSERT OR IGNORE INTO intraday_signal
                       (date, code, mode, modes, state, first_seen, last_update, reason)
                       VALUES (?,?,?,?,'WATCH',now(),now(),?)""",
                    [today, r["code"], r["mode"], r["mode"],
                     f"盘中补扫 {r['mode']}（{r.get('名称','')} 涨{r['pct']:.1f}%）"])
        added += 1
    if verbose and added:
        print(f"  盘中补扫命中 {len(res)} 只，按涨幅新增 {added} 只观察（上限 {MAX_TRACK}）", flush=True)
    return added



def _already_running(name: str) -> bool:
    """单实例：用命名互斥体，避免 PID 被复用导致的误判"""
    import ctypes
    try:
        h = ctypes.windll.kernel32.CreateMutexW(None, False, f"Global\\stock_assistant_signal_engine")
        if ctypes.windll.kernel32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
            return True
        globals()["_MUTEX_" + name] = h                      # 持有句柄到进程结束
        return False
    except Exception:  # noqa: BLE001
        return False


def emit(ev: dict):
    os.makedirs(EVENT_DIR, exist_ok=True)
    p = os.path.join(EVENT_DIR, f"events_{datetime.now():%Y%m%d}.jsonl")
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def record_slots(con, today: str, verbose=True) -> int:
    """时段名额：每个时段每个模式取 2 只（BUY 优先），写 slot_pick"""
    w = current_window()
    if not w:
        return 0
    df = con.execute("""
        SELECT s.mode, s.code, s.state, s.last_price, s.reason, m.name
        FROM intraday_signal s LEFT JOIN stk_meta m ON s.code = m.code
        WHERE s.date = ? AND s.state IN ('BUY','NEAR')
    """, [today]).df()
    if df.empty:
        return 0
    added = 0
    for mode, g in df.groupby("mode"):
        have = con.execute("""SELECT count(*) FROM slot_pick
                              WHERE date=? AND mode=? AND slot_window=?""",
                           [today, mode, w]).fetchone()[0]
        need = SLOT_PER_WINDOW - have
        if need <= 0:
            continue
        g = g.assign(_p=g["state"].map({"BUY": 0, "NEAR": 1}).fillna(2)).sort_values("_p")
        for _, r in g.head(need).iterrows():
            con.execute("""INSERT OR IGNORE INTO slot_pick
                           (date, mode, slot_window, code, name, price, score, reason, created_at)
                           VALUES (?,?,?,?,?,?,?,?,now())""",
                        [today, mode, w, r["code"], r.get("name"), r["last_price"],
                         0.0, (r["reason"] or "")[:60]])
            added += 1
    if verbose and added:
        print(f"  [{w}] 名额入表 {added} 只", flush=True)
    return added


def run_once(con, today: str, verbose=True) -> int:
    rows = con.execute(
        "SELECT code, mode, modes, state, buy_price, trigger_price FROM intraday_signal WHERE date=?",
        [today]).df()
    if rows.empty:
        return 0
    codes = rows["code"].tolist()
    try:
        qs = feed.quote(codes)
    except Exception as e:  # noqa: BLE001
        print(f"报价失败 {str(e)[:60]}", flush=True)
        return 0
    qmap = {r["代码"]: r for _, r in qs.iterrows()}
    posmap = {}
    try:
        for code, stop, tgt in con.execute(
                "SELECT code, stop_price, target_price FROM positions WHERE status='open'").fetchall():
            posmap[code] = (stop, tgt)
    except Exception:  # noqa: BLE001
        posmap = {}
    changed = 0
    for _, s in rows.iterrows():
        q = qmap.get(s["code"])
        if q is None:
            continue
        if s["mode"] == "POS" and s["code"] in posmap:
            stop, tgt = posmap[s["code"]]
            px = float(q.get("现价") or 0)
            if stop and px and px <= float(stop):
                new, why = "SL", f"跌破止损 {stop}（现价 {px:.2f}）"
            elif tgt and px and px >= float(tgt):
                new, why = "TP", f"触及目标 {tgt}（现价 {px:.2f}）"
            else:
                new, why = s["state"], "持仓中"
        else:
            new, why = judge(q, s["state"], s["buy_price"], s["trigger_price"])
        price = float(q.get("现价") or 0)
        if new == "BUY":      # 快照达标后再用分时确认一次承接
            ok, note = confirm_minute(s["code"], price)
            if not ok:
                new, why = "NEAR", "分时承接不足：" + note
        low = min(float(q.get("最低") or price), price)
        ms = minute_score(q.get("现价"), q.get("均价"), q.get("今开"), q.get("量比"))
        if new != s["state"]:
            changed += 1
            buy_time = datetime.now() if new == "BUY" else None
            con.execute("""UPDATE intraday_signal
                           SET state=?, reason=?, last_price=?, low_price=?,
                               last_update=now(),
                               buy_time=coalesce(buy_time, ?),
                               buy_price=CASE WHEN ?='BUY' THEN ? ELSE buy_price END,
                               trigger_price=CASE WHEN ?='BUY' THEN ? ELSE trigger_price END
                           WHERE date=? AND code=?""",
                        [new, why, price, low, buy_time, new, price, new, price,
                         today, s["code"]])
            if ms is not None:
                con.execute("UPDATE intraday_signal SET m_score=? WHERE date=? AND code=?",
                            [ms, today, s["code"]])
            PUSH_STATES = ("BUY", "FAIL", "WEAK", "ZT", "TP", "SL")
            ev = {"time": datetime.now().strftime("%H:%M:%S"), "code": s["code"],
                  "mode": s["mode"], "state": new, "price": round(price, 2),
                  "pct": round(float(q.get("涨跌幅") or 0), 2),
                  "name": q.get("名称"), "reason": why}
            if new in PUSH_STATES:
                emit(ev)
            if verbose:
                print(f"  [{new}] {ev['name']} {s['code']} {price:.2f} "
                      f"({ev['pct']:+.1f}%) {why}", flush=True)
        else:
            con.execute("""UPDATE intraday_signal
                           SET last_price=?, low_price=?, last_update=now(),
                               m_score=coalesce(?, m_score)
                           WHERE date=? AND code=?""",
                        [price, low, ms, today, s["code"]])
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--seed-only", action="store_true")
    ap.add_argument("--reset", action="store_true", help="清掉当日状态后重来（测试用）")
    ap.add_argument("--interval", type=int, default=30)
    ap.add_argument("--until", default="14:57")
    a = ap.parse_args()
    try:  # pythonw 没有控制台，print 会被丢掉；落盘才能事后查（2026-11-27 加，
        # 这次「补扫 NameError 静默失败」就是因为没有日志才一直没被发现）
        _log = open(os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "db", "engine.log"),
            "a", encoding="utf-8", buffering=1)
        sys.stdout = _log
        sys.stderr = _log
        print(f"\n===== 引擎启动 {datetime.now():%Y-%m-%d %H:%M:%S} =====", flush=True)
    except Exception:  # noqa: BLE001
        pass
    try:  # 降优先级，不抢前台
        import ctypes
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    except Exception:  # noqa: BLE001
        pass

    if _already_running("signal_engine"):
        print("已有引擎在运行，退出", flush=True)
        return 0
    if date.today().weekday() >= 5:      # 周末不跑（2026-11-28/29 灌过两天假数据）
        print("周末，引擎不启动", flush=True)
        return 0
    today = str(date.today())
    con = connect()
    if a.reset:
        con.execute("DELETE FROM intraday_signal WHERE date=?", [today])
    n = seed(con, today)
    con.close()
    print(f"状态表：今日 {n} 只（模式匹配 + 持仓）", flush=True)
    if a.seed_only:
        return 0
    if a.once:
        con = connect()
        c = run_once(con, today)
        con.close()
        print(f"一轮完成，状态变化 {c} 条")
        return 0
    print(f"开始盯盘：每 {a.interval} 秒一轮，{a.until} 收工", flush=True)
    rounds = 0
    full_every = max(2, int(1800 / max(a.interval, 5)))     # 约 30 分钟一次
    while True:
        rounds += 1
        # 每轮短连接：DuckDB 单写者，长连接会把整个交易时段的库锁死
        try:
            con = connect()
            if rounds == 2 or rounds % full_every == 0:
                full_scan_into(con, today)
            record_slots(con, today)
            run_once(con, today)
        except Exception as e:  # noqa: BLE001
            print(f" 轮次异常 {type(e).__name__}: {str(e)[:60]}", flush=True)
        finally:
            try:
                con.close()
            except Exception:  # noqa: BLE001
                pass
        if datetime.now().strftime("%H:%M") >= a.until:
            print("到点收工", flush=True)
            break
        time.sleep(a.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
