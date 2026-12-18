# -*- coding: utf-8 -*-
"""冒烟体检：改完东西跑这一条，通过才算没破坏功能。

覆盖三件事（不做任何联网、不写库，几秒出结果）：
  1. 配置与关键文件（数据库、README、Web 入口、示例配置）
  2. 数据水位（日K / 涨停推导 / 信号 的日期是否对齐）
  3. 语法（scripts/ 与 app/ 全部 py_compile）

用法：
    python scripts/smoke.py
    python scripts/smoke.py -v
退出码 0 = 通过。
"""
from __future__ import annotations

import os
import py_compile
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import settings  # noqa: E402

BASE = settings.BASE
FAILS: list[str] = []


def ok(step: str, detail: str):
    print(f"[{step}] OK   {detail}")


def bad(step: str, detail: str):
    print(f"[{step}] FAIL {detail}")
    FAILS.append(f"{step}: {detail}")


def check_paths():
    required = {
        "数据库": settings.DB_PATH,
        "README": os.path.join(BASE, "README.md"),
        "Web 入口": os.path.join(BASE, "app", "index.html"),
        "示例配置": os.path.join(BASE, "config", "groups.example.yaml"),
    }
    miss = [f"{k}（{v}）" for k, v in required.items() if not os.path.exists(v)]
    if miss:
        bad("1/3 配置", "缺失 " + "；".join(miss))
    else:
        ok("1/3 配置", f"BASE={BASE}")


def check_data():
    try:
        import duckdb
        con = duckdb.connect(settings.DB_PATH, read_only=True)
        try:
            bar = con.execute("SELECT max(date) FROM bar_daily").fetchone()[0]
            zt = con.execute("SELECT max(date) FROM zt_derived").fetchone()[0]
            sig = con.execute("SELECT max(signal_date) FROM signals").fetchone()[0]
            n = con.execute("SELECT count(*) FROM bar_daily WHERE date=?", [bar]).fetchone()[0]
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001
        bad("2/3 数据", f"{type(e).__name__}: {str(e)[:60]}")
        return
    same = len({str(bar), str(zt), str(sig)}) == 1
    detail = f"日K={bar} 涨停={zt} 信号={sig}" + ("" if same else "  ← 不一致")
    is_demo = "demo" in os.path.basename(settings.DB_PATH).lower()
    if same and (n >= 4000 or is_demo):
        ok("2/3 数据", detail + ("（演示库）" if is_demo else ""))
    elif not same:
        bad("2/3 数据", detail + "（运行 scripts/fill_gaps.py 补齐）")
    else:
        bad("2/3 数据", detail + f"（当日仅 {n} 只，疑似快照失败）")


def check_syntax():
    cache = os.path.join(BASE, "data", "cache")
    os.makedirs(cache, exist_ok=True)
    py = [os.path.join(BASE, "scripts", f) for f in os.listdir(os.path.join(BASE, "scripts"))
          if f.endswith(".py")]
    app_dir = os.path.join(BASE, "app")
    if os.path.isdir(app_dir):
        py += [os.path.join(app_dir, f) for f in os.listdir(app_dir) if f.endswith(".py")]
    errs = []
    for f in py:
        try:
            py_compile.compile(f, doraise=True, cfile=os.path.join(cache, "_smoke.pyc"))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{os.path.basename(f)}: {type(e).__name__}")
    if errs:
        bad("3/3 语法", "; ".join(errs[:3]))
    else:
        ok("3/3 语法", f"{len(py)} 个文件全部通过")


def main() -> int:
    check_paths()
    check_data()
    check_syntax()
    print("PASS" if not FAILS else f"FAIL {len(FAILS)} 项")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
