# -*- coding: utf-8 -*-
"""全市场行业归属（东财 f100），慢速翻页 + 断点续跑

背景：新浪行业只有 49 个粗分类，覆盖不全（2026-11-23 实测：150 只涨停只覆盖 62 只）。
东财 clist 的 f100 = 所属行业，覆盖约 5,400 只，粒度更细（约 86 个行业）。
限制：IP 级限流，单页 100 条，必须翻页且不能快。

用法：
    python fetch_industry.py            # 全量，失败的行业保持原值
    python fetch_industry.py --pages 20 # 只跑前 20 页（试探）
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed   # noqa: E402
import store  # noqa: E402

FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
FIELDS = "f12,f14,f100"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=70)
    ap.add_argument("--sleep", type=float, default=0.6)
    a = ap.parse_args()

    rows, total, fails = [], None, 0
    for pn in range(1, a.pages + 1):
        try:
            js = feed._em_json(f"/api/qt/clist/get?pn={pn}&pz=100&po=1&np=1"
                               f"&fltt=2&invt=2&fid=f3&fs={FS}&fields={FIELDS}")
            data = js.get("data") or {}
            diff = data.get("diff") or []
            if total is None:
                total = data.get("total")
            if not diff:
                break
            for d in diff:
                code, name, ind = d.get("f12"), d.get("f14"), d.get("f100")
                if code and ind:
                    rows.append({"code": feed.norm(code), "name": name, "industry": ind})
            print(f"  第{pn}页 累计 {len(rows)} / total={total}", flush=True)
            if total and pn * 100 >= int(total):
                break
        except Exception as e:  # noqa: BLE001
            fails += 1
            print(f"  第{pn}页失败 {str(e)[:60]}", flush=True)
            if fails >= 3:
                print("连续失败，熔断退出（已抓到的先落库）", flush=True)
                break
            time.sleep(20)
        time.sleep(a.sleep)

    if not rows:
        print("没抓到行业，退出")
        return 1
    df = pd.DataFrame(rows).drop_duplicates("code")
    df["board"] = df["code"].str[:2]
    df["updated_at"] = pd.Timestamp.now()

    con = store.connect()
    try:
        store.init_schema(con)
        store.merge_preserve(con, "stk_meta", df, ["code"], protected=[])
        have = con.execute("SELECT count(*) FROM stk_meta WHERE industry IS NOT NULL").fetchone()[0]
        inds = con.execute("SELECT count(DISTINCT industry) FROM stk_meta WHERE industry IS NOT NULL").fetchone()[0]
    finally:
        con.close()
    print(f"写入 {len(df)} 只；库内有行业 {have} 只 / {inds} 个行业")
    return 0


if __name__ == "__main__":
    sys.exit(main())
