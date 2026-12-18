# -*- coding: utf-8 -*-
"""给几只票画「收盘 + MA30 + 成交量」三联图，用来对齐形态。

用法：python scripts/plot_shape.py sz300949 sz002980 sh603629 --days 120
输出：outputs/shape_<code>.png
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="+")
    ap.add_argument("--days", type=int, default=120)
    a = ap.parse_args()

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    # 中文字体
    for f in ("Microsoft YaHei", "SimHei"):
        try:
            font_manager.findfont(f, fallback_to_default=False)
            plt.rcParams["font.sans-serif"] = [f]
            break
        except Exception:  # noqa: BLE001
            continue
    plt.rcParams["axes.unicode_minus"] = False

    con = store.connect(read_only=True)
    try:
        for code in a.codes:
            df = con.execute("""
                SELECT date, open, high, low, close, volume FROM bar_daily
                WHERE code = ? ORDER BY date DESC LIMIT ?
            """, [code, a.days]).df().iloc[::-1].reset_index(drop=True)
            if df.empty:
                continue
            df["ma30"] = df["close"].rolling(30).mean()
            df["v5"] = df["volume"].rolling(5).mean()

            fig, (ax, ax2) = plt.subplots(2, 1, figsize=(12, 6), sharex=True,
                                          gridspec_kw={"height_ratios": [3, 1]})
            x = range(len(df))
            ax.plot(x, df["close"], lw=1.2, color="#2563eb", label="close")
            ax.plot(x, df["ma30"], lw=1.2, color="#f59e0b", label="MA30")
            ax.fill_between(x, df["low"], df["high"], color="#93c5fd", alpha=0.25)
            ax.legend(loc="upper left", fontsize=8)
            ax.set_title(code)
            ax.grid(alpha=0.2)

            ax2.bar(x, df["volume"], color="#94a3b8", width=0.7)
            ax2.plot(x, df["v5"], color="#ef4444", lw=1)
            ax2.grid(alpha=0.2)

            step = max(1, len(df) // 8)
            ax2.set_xticks(list(x)[::step])
            ax2.set_xticklabels([str(d)[5:10] for d in df["date"]][::step], fontsize=7)

            out = os.path.join(BASE, "outputs", f"shape_{code}.png")
            fig.tight_layout()
            fig.savefig(out, dpi=110)
            plt.close(fig)
            print("saved", out)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
