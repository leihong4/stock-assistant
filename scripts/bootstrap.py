# -*- coding: utf-8 -*-
"""环境初始化 / 自检：第一次跑项目时用。

    python scripts/bootstrap.py            # 只检查并建空库（不联网）
    python scripts/bootstrap.py --fetch    # 再抓一次最小数据（可能被限流）
    python scripts/bootstrap.py --demo     # 建演示库（合成数据，不联网）

幂等：表已存在就跳过，不覆盖已有数据。
"""
from __future__ import annotations

import argparse
import importlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import settings  # noqa: E402

BASE = settings.BASE
REQ = ["duckdb", "pandas", "requests"]


def check_env() -> list[str]:
    bad = []
    for m in REQ:
        try:
            importlib.import_module(m)
        except Exception:  # noqa: BLE001
            bad.append(m)
    return bad


def ensure_dirs() -> None:
    for d in (os.path.join(BASE, "db"), os.path.join(BASE, "data", "cache"), os.path.join(BASE, "outputs")):
        os.makedirs(d, exist_ok=True)


def init_db() -> None:
    import store
    con = store.connect()
    try:
        store.init_schema(con)
        n = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema='main'").fetchone()[0]
        print(f"库已就绪：{settings.DB_PATH}（{n} 张表）")
    finally:
        con.close()


def fetch_min() -> None:
    """最小抓取：只抓最近 2 天池子/日K，足够把页面点亮。"""
    import subprocess
    for script, args in (("etl.py", ["--days", "2"]), ("etl_snap.py", [])):
        print(f"→ {script} {' '.join(args)}")
        r = subprocess.run([settings.PYTHON, os.path.join(BASE, "scripts", script)] + args,
                           cwd=BASE, capture_output=True, text=True, encoding="utf-8", errors="replace")
        print("  " + ((r.stdout or "").strip().splitlines()[-1:] or ["(no output)"])[0])
        if r.returncode != 0:
            print("  失败（限流？稍后重跑即可）: " + (r.stderr or "")[-200:])


def demo() -> int:
    """生成合成演示库（不联网，不碰真实库）。"""
    import subprocess
    print("→ demo_seed.py（合成数据，仅用于演示）")
    r = subprocess.run([settings.PYTHON, os.path.join(BASE, "scripts", "demo_seed.py")], cwd=BASE)
    if r.returncode == 0:
        print('看演示：$env:SA_DB_PATH="db/demo.duckdb"; python app/server.py --port 8800')
    return r.returncode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()

    bad = check_env()
    if bad:
        print("缺少依赖：" + ", ".join(bad))
        print("请先 pip install -r requirements.txt")
        return 2
    print(f"Python {sys.version.split()[0]} · BASE={BASE}")
    ensure_dirs()
    init_db()
    if a.demo:
        return demo()
    if a.fetch:
        fetch_min()
    print("完成。下一步：运行 `python scripts/smoke.py`，或 `python app/launcher.py` 打开页面。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
