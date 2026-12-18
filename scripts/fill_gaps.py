# -*- coding: utf-8 -*-
"""补齐缺口：最近 N 个交易日里，涨停推导 / 信号缺的就地补。

为什么要它：daily.py 只跑"当天"。机器连着几天不开，就会留下空洞——
2026-12-01 / 12-02 的信号就是这么空着的，直到 12-05 才发现。
这个脚本按**交易日**挨个查（不是按自然日），缺哪天补哪天，幂等。

注意：DuckDB 跨进程单写者，所以检测用的连接必须先 close 再拉子进程，
不能让父进程握着读连接去调 scan.py（2026-12-03 的教训）。

用法：
    python fill_gaps.py --days 10
    python fill_gaps.py --days 30 --dry-run
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)
import store  # noqa: E402

PY = sys.executable


def run(script: str, *args: str) -> int:
    r = subprocess.run([PY, os.path.join(SCRIPT_DIR, script), *args],
                       cwd=BASE, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    for line in (r.stdout or "").strip().splitlines()[-1:]:
        print("   " + line)
    if r.returncode != 0:
        print("   ERR " + (r.stderr or "")[-300:])
    return r.returncode


def snapshot(days: int):
    con = store.connect(read_only=True)
    try:
        dates = [str(r[0]) for r in con.execute(
            "SELECT DISTINCT date FROM bar_daily ORDER BY date DESC LIMIT ?", [days]).fetchall()]
        out = []
        for d in dates:
            bars = con.execute("SELECT count(*) FROM bar_daily WHERE date=?", [d]).fetchone()[0]
            zt = con.execute("SELECT count(*) FROM zt_derived WHERE date=?", [d]).fetchone()[0]
            sig = con.execute("SELECT count(*) FROM signals WHERE signal_date=?", [d]).fetchone()[0]
            out.append((d, bars, zt, sig))
        return out
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    rows = snapshot(a.days)
    miss_zt = [d for d, bars, zt, sig in rows if bars >= 4000 and zt == 0]
    miss_sig = [d for d, bars, zt, sig in rows if bars >= 4000 and zt > 0 and sig == 0]

    print(f"检查 {len(rows)} 个交易日：涨停推导缺 {len(miss_zt)} 天，信号缺 {len(miss_sig)} 天")
    if miss_zt:
        print("  zt 缺: " + ", ".join(miss_zt))
    if miss_sig:
        print("  信号缺: " + ", ".join(miss_sig))
    if a.dry_run or not (miss_zt or miss_sig):
        return 0

    if miss_zt:
        print("  → 重算涨停推导")
        run("derive_zt.py", "--build", "--days", str(a.days + 2))
    for d in miss_sig:
        print(f"  → 补 {d} 的信号")
        run("scan.py", "--date", d)
    return 0


if __name__ == "__main__":
    sys.exit(main())
