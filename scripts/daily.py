# -*- coding: utf-8 -*-
"""每日一条管道：数据入库 → 校验闸门 → 扫描 → 次日回顾

为什么要它：原来的流程靠人记（2026-11-23 就漏了「全市场日K / 涨停推导 /
市场情绪」三步，导致扫描用 75% 的旧数据出结论）。这个脚本把顺序写死，
并在扫描前做数据健康检查，不合格就不出结论。

用法：
    python daily.py                 # 收盘后跑（默认今天）
    python daily.py --date 2026-11-23
    python daily.py --skip-etl      # 只重算扫描/回顾（数据已就绪时）
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime

import pandas as pd

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)
import store  # noqa: E402

PY = sys.executable
LOG_DIR = os.path.join(BASE, "db")


def lower_priority():
    """自动任务降优先级：把本进程设为 BelowNormal，子进程继承，
    避免 15:35 跑批时抢占前台（游戏/视频）的 CPU。"""
    try:
        import ctypes
        BELOW_NORMAL = 0x4000
        h = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.kernel32.SetPriorityClass(h, BELOW_NORMAL)
    except Exception:  # noqa: BLE001
        pass


LOG_FILE = os.path.join(BASE, "db", "daily.log")


def log(msg: str):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def run(script: str, *args: str) -> int:
    cmd = [PY, os.path.join(SCRIPT_DIR, script), *args]
    r = subprocess.run(cmd, cwd=BASE, capture_output=True, text=True, encoding="utf-8", errors="replace")
    tail = (r.stdout or "").strip().splitlines()[-3:]
    for line in tail:
        print("    " + line, flush=True)
    if r.returncode != 0:
        print((r.stderr or "")[-800:], flush=True)
    return r.returncode


def health(con, date: str) -> dict:
    """数据健康检查：覆盖率 / 涨停推导 / 行业归属 / 市场情绪一致性"""
    listed = con.execute("SELECT count(*) FROM stk_meta").fetchone()[0]
    bars = con.execute("SELECT count(*) FROM bar_daily WHERE date=?", [date]).fetchone()[0]
    zt = con.execute("SELECT count(*) FROM zt_derived WHERE date=? AND is_zt", [date]).fetchone()[0]
    zt_pool = con.execute("SELECT count(*) FROM zt_pool WHERE date=?", [date]).fetchone()[0]
    ind = con.execute("""SELECT count(*) FROM zt_derived z JOIN stk_meta m ON z.code=m.code
                         WHERE z.date=? AND z.is_zt AND m.industry IS NOT NULL""", [date]).fetchone()[0]
    md = con.execute("SELECT zt_n, up_n, down_n FROM market_daily WHERE date=?", [date]).fetchall()
    cov = bars / listed if listed else 0
    return {"listed": listed, "bars": bars, "coverage": cov, "zt": zt, "zt_pool": zt_pool,
            "zt_ind": ind, "market": md[0] if md else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--skip-etl", action="store_true")
    a = ap.parse_args()
    lower_priority()
    date = a.date or datetime.now().strftime("%Y-%m-%d")

    log(f"开始 date={date}")
    # DuckDB 跨进程单写者：init 完必须立刻放锁，否则下面每个子进程
    # （etl / etl_snap / derive_zt / scan）都 IOException 打不开库。
    # 2026-12-03 查实：daily.py 自己就是那句"另一个程序"，流水线一直没跑通。
    _con = store.connect()
    try:
        store.init_schema(_con)
    finally:
        _con.close()

    if not a.skip_etl:
            log("① 池子/龙虎榜/指数/池内日K")
            run("etl.py", "--days", "3")
            log("② 全市场当日日K（快照，~93 请求）")
            rc = run("etl_snap.py", "--date", date)
            # 腾讯批量报价偶发抽风（2026-11-24 就整段失败过），最多再试 3 次、退避加长
            import time as _t
            for wait in (40, 90, 180):
                if rc == 0:
                    break
                log(f"   快照失败，等 {wait} 秒重试")
                _t.sleep(wait)
                rc = run("etl_snap.py", "--date", date)
            if rc != 0:
                log("   仍失败，覆盖率闸门会拦")
            log("③ 涨跌停推导（增量，只算最近 5 个交易日）")
            run("derive_zt.py", "--build", "--days", "5")
            log("④ 市场情绪")
            run("etl.py", "--only", "mkt", "--days", "3")
            log("⑤ 特征表")
            run("etl.py", "--only", "feat", "--days", "3")

    log("⑥ 数据健康闸门")
    _con = store.connect(read_only=True)
    try:
        h = health(_con, date)
    finally:
        _con.close()

    print(f"    覆盖 {h['bars']}/{h['listed']} = {h['coverage']:.1%}；"
          f"涨停 推导 {h['zt']} / 池子 {h['zt_pool']}；涨停有行业 {h['zt_ind']}/{h['zt']}")
    if h["market"]:
        print(f"    情绪 涨停{h['market'][0]} 上涨{h['market'][1]} 下跌{h['market'][2]}")
    fail, warn = [], []
    if h["coverage"] < 0.90:
        fail.append(f"日K覆盖率 {h['coverage']:.1%} < 90%")
    if h["zt"] < max(1, h["zt_pool"] * 0.5) and h["zt_pool"]:
        fail.append(f"涨停推导 {h['zt']} 与池子 {h['zt_pool']} 差异过大（推导没跑？）")
    if h["zt"] and h["zt_ind"] < h["zt"] * 0.3:
        fail.append(f"涨停行业归属 {h['zt_ind']}/{h['zt']} < 30%（板块统计基本不可用）")
    elif h["zt"] and h["zt_ind"] < h["zt"] * 0.9:
        warn.append(f"涨停行业归属 {h['zt_ind']}/{h['zt']} < 90% → A 类（板块涨停数）会偏少")
    for w in warn:
        print("    ! " + w)
    if fail:
        print("\n** 闸门未通过：跳过选股扫描，但回顾/跟踪照常跑（它们只用历史数据）**")
        for f in fail:
            print("   - " + f)
        print("   补数后重跑：python daily.py --date " + date + " --skip-etl")
        log("⑧ 次日回顾（闸门失败也执行，避免跟踪断档）")
        run("review.py", "update")
        log("⑨ 规则调整检查")
        run("review.py", "policy")
        return 2

    log("⑥.5 龙虎榜席位明细 + 砸盘王标记")
    run("fetch_seats.py", "--days", "5")
    run("seat_blacklist.py")

    log("⑦ 扫描（九类 A–I）")
    run("scan.py", "--date", date)
    log("⑦.2 涨停原因（同花顺异动解读，零 token）")
    run("ths_reason.py", "--date", date)
    log("⑦.5 综合评分落库（日K百分位 + 分时承接）")
    run("score_pick.py", "--date", date)
    log("⑦.6 缺口补齐（最近 10 个交易日，缺哪天补哪天）")
    run("fill_gaps.py", "--days", "10")
    log("⑧ 次日回顾（T+1 判定 / T+5 到期关闭）")
    run("review.py", "update")
    log("⑨ 规则调整检查")
    run("review.py", "policy")
    log("完成")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        # pythonw 没有控制台，异常默认全丢；至少落一行日志，否则下次还是查不出
        import traceback
        log("崩溃 " + traceback.format_exc().replace("\n", " | ")[:800])
        sys.exit(1)
