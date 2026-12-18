# -*- coding: utf-8 -*-
"""申万一级行业归属（31 个），写入 stk_meta.ind_sw —— 不覆盖原有的 industry

为什么：东财 push2 被 IP 限流（行业 86 个拿不到），新浪 49 个行业只覆盖沪深主板+
创业板（科创板/北交所缺失，全市场只 47%）。申万通道走 index_component_sw，
不受 push2 限流，能覆盖全 A。

字段独立存 ind_sw，避免和 industry（新浪粗分类）混用两种口径。

用法：python fetch_industry_sw.py
"""
from __future__ import annotations

import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

# 申万 2021 版一级行业（代码稳定、公开）
SW_L1 = {
    "801010": "农林牧渔", "801030": "基础化工", "801040": "钢铁", "801050": "有色金属",
    "801080": "电子", "801110": "家用电器", "801120": "食品饮料", "801130": "纺织服饰",
    "801140": "轻工制造", "801150": "医药生物", "801160": "公用事业", "801170": "交通运输",
    "801180": "房地产", "801200": "商贸零售", "801210": "社会服务", "801230": "综合",
    "801710": "建筑材料", "801720": "建筑装饰", "801730": "电力设备", "801740": "国防军工",
    "801750": "计算机", "801760": "传媒", "801770": "通信", "801780": "银行",
    "801790": "非银金融", "801880": "汽车", "801890": "机械设备", "801950": "煤炭",
    "801960": "石油石化", "801970": "环保", "801980": "美容护理",
}


def main():
    import akshare as ak
    con = store.connect()
    try:
        store.init_schema(con)
        con.execute("ALTER TABLE stk_meta ADD COLUMN IF NOT EXISTS ind_sw VARCHAR")
    finally:
        con.close()

    rows, ok, fail = [], 0, []
    for code, name in SW_L1.items():
        try:
            df = ak.index_component_sw(symbol=code)
            if df is None or df.empty:
                fail.append(name)
                continue
            for _, r in df.iterrows():
                c = str(r["证券代码"]).zfill(6)
                rows.append({"code": store.norm_code(c) if hasattr(store, "norm_code") else _norm(c),
                             "ind_sw": name})
            ok += 1
            print(f"  {name}: {len(df)} 只", flush=True)
        except Exception as e:  # noqa: BLE001
            fail.append(name)
            print(f"  {name} 失败 {str(e)[:50]}", flush=True)
        time.sleep(0.4)

    if not rows:
        print("没有取到任何行业，退出")
        return 1
    df = pd.DataFrame(rows).drop_duplicates("code")
    con = store.connect()
    try:
        store.merge_preserve(con, "stk_meta", df, ["code"], protected=["industry", "name"])
        cov = con.execute("""
            SELECT count(*) FILTER (WHERE m.ind_sw IS NOT NULL),
                   count(*) FILTER (WHERE m.ind_sw IS NOT NULL AND z.is_zt)
            FROM bar_daily b JOIN stk_meta m ON b.code = m.code
            LEFT JOIN zt_derived z ON b.code = z.code AND b.date = z.date
            WHERE b.date = (SELECT max(date) FROM bar_daily)
        """).fetchone()
    finally:
        con.close()
    print(f"写入 {len(df)} 只；次日个股覆盖 {cov[0]} 只，其中涨停 {cov[1]} 只有行业")
    print(f"成功 {ok}/{len(SW_L1)} 个行业" + (f"，失败：{fail}" if fail else ""))
    return 0


def _norm(c6: str) -> str:
    if c6.startswith(("60", "68", "90")):
        return "sh" + c6
    if c6.startswith(("4", "8", "92")):
        return "bj" + c6
    return "sz" + c6


if __name__ == "__main__":
    sys.exit(main())
