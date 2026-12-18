# -*- coding: utf-8 -*-
"""盯盘守护（2026-11-25 起只管引擎，浮窗已删除）

职责只剩两件：
  1. 交易时段确保 `signal_engine.py` 在跑（挂了就拉起来）；
  2. 收盘后自愈：库内最新日K还不是今天，就自动补抓（腾讯抽风兜底）。

浮窗（panel/）已按用户要求删除，`启动盯盘.vbs` 现在只起引擎。

用法：python ensure_watch.py [--force]
"""
from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
from datetime import date as _d
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from settings import PYTHONW as PYW  # noqa: E402  唯一的本机路径来源
ENGINE = os.path.join(BASE, "scripts", "signal_engine.py")
LOG = os.path.join(BASE, "db", "watch_guard.log")


def log(msg: str):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def mutex_held(name: str) -> bool:
    """引擎用命名互斥体做单实例，查它是否已被占用（比找窗口可靠）"""
    try:
        h = ctypes.windll.kernel32.CreateMutexW(None, False, f"Global\\stock_assistant_{name}")
        exists = ctypes.windll.kernel32.GetLastError() == 183
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
        return bool(exists)
    except Exception:  # noqa: BLE001
        return False


SPAWN_LOCK = os.path.join(BASE, "db", "engine_spawn.lock")


def acquire_spawn_lock(ttl: int = 90) -> bool:
    """拉起引擎的互斥锁（文件锁）。

    2026-11-30 事故：电脑 08:19 睡眠、11:48 唤醒，计划任务补跑。
    守卫在 11:48:42 和 11:48:49 各跑了一次（补跑 + 正点），两次都看到互斥体空闲，
    于是各起了一个引擎——两个引擎抢 DuckDB 写锁，日志里一串 IOException。
    引擎自己的命名互斥体挡不住这种 1~2 秒内的并发，所以在拉起前加一把文件锁。
    """
    import time
    try:
        if os.path.exists(SPAWN_LOCK):
            if time.time() - os.path.getmtime(SPAWN_LOCK) < ttl:
                return False                     # 别人刚拉过，等它起来
            os.remove(SPAWN_LOCK)                # 过期锁（上次没清）
    except Exception:  # noqa: BLE001
        pass
    try:
        fd = os.open(SPAWN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False
    except Exception:  # noqa: BLE001
        return False


def start_engine():
    if not acquire_spawn_lock():
        log("引擎拉起锁被占用（另一个守卫刚拉过），本次跳过")
        return
    subprocess.Popen([PYW, ENGINE], cwd=BASE, creationflags=0x00000008)
    log(f"已派发引擎进程（锁 {SPAWN_LOCK}）")


DB = os.path.join(BASE, "db", "market.duckdb")
DAILY = os.path.join(BASE, "scripts", "daily.py")
DAILY_LOCK = os.path.join(BASE, "db", "daily_catchup.lock")
STATUS = os.path.join(BASE, "db", "data_status.json")


def _file_lock(path: str, ttl: int) -> bool:
    """简单的文件锁：拿不到说明别人正在补，跳过本轮。"""
    import time
    try:
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
            return False
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False
    except Exception:  # noqa: BLE001
        return False


def heal_data():
    """盘后自愈：当日日K / 涨停推导缺了，就地补跑 daily.py。

    2026-12-03 事故：15:35 的计划任务崩在 daily.py「自持写锁」上，
    pythonw 吞掉异常、日志一字没有，连停 3 个交易日（zt_derived 停在 11-27）。
    现在改由 5 分钟一次的守卫兜底——开机后的任意时刻都会补，不必卡着 15:35。
    """
    try:
        import json
        import duckdb
        now = datetime.now()
        if now.weekday() >= 5:
            return
        if not ("15:45" <= now.strftime("%H:%M") <= "23:30"):
            return

        t = _d.today().isoformat()
        try:
            con = duckdb.connect(DB, read_only=True)
            try:
                bars = con.execute("SELECT count(*) FROM bar_daily WHERE date=?", [t]).fetchone()[0]
                zt = con.execute("SELECT count(*) FROM zt_derived WHERE date=?", [t]).fetchone()[0]
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            return                          # 别人正在写库，下一轮再说

        ok = bars >= 4000 and zt > 0
        try:
            with open(STATUS, "w", encoding="utf-8") as f:
                json.dump({"checked_at": now.strftime("%Y-%m-%d %H:%M:%S"), "date": t,
                           "bars": bars, "zt": zt, "ok": ok}, f, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
        if ok or not _file_lock(DAILY_LOCK, 1800):
            return

        log(f"数据不全（日K {bars} / 涨停 {zt}）→ 补跑 daily.py")
        try:
            subprocess.run([PYW, DAILY], cwd=BASE, creationflags=0x00000008, timeout=2400)
            log("补跑结束")
        finally:
            try:
                os.remove(DAILY_LOCK)
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        log(f"数据自愈失败 {type(e).__name__}: {str(e)[:80]}")


def in_trading_window() -> bool:
    if datetime.now().weekday() >= 5:        # 周末不跑（2026-11-28/29 就是这么灌进来两天假数据的）
        return False
    hm = datetime.now().strftime("%H:%M")
    return "09:10" <= hm <= "15:10"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    heal_data()

    running = mutex_held("signal_engine")
    if a.force or (in_trading_window() and not running):
        log(f"引擎未运行（互斥体={'占用' if running else '空闲'}）→ 拉起")
        start_engine()
    log(f"检查完成：引擎={'在跑' if running else '未跑'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
