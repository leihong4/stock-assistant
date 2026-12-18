# -*- coding: utf-8 -*-
"""索引巡检：防止「有文件没登记 / 指针指向空 / 临时文件残留」。

用法：python scripts/index_check.py
退出码 0 = 干净；1 = 有问题（清单打印在前 20 行内）。
规则来源：AGENTS.md §十 项目索引制度。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "INDEX.md"

# 需要被登记的文件类型
EXT = (".py", ".md", ".yaml", ".yml", ".html", ".json", ".sqlite", ".duckdb", ".vbs")
# 扫描目录 -> 后缀
SCAN = {
    "scripts": (".py",),
    "app": (".py",),
    "memory": (".md",),
    "docs": (".md",),
    "config": (".yaml", ".yml"),
}
IGNORE_NAME = {"__init__.py", "index_check.py"}


def main() -> int:
    if not INDEX.exists():
        print("ERR: INDEX.md 不存在")
        return 1
    text = INDEX.read_text(encoding="utf-8")

    declared = set()
    for tok in re.findall(r"`([^`]+)`", text):
        tok = tok.strip().replace("\\", "/")
        if not tok.endswith(EXT):
            continue
        # 反引号里可能是整条命令（"python scripts/smoke.py"），只取路径那一段
        for part in tok.split():
            if part.endswith(EXT):
                tok = part
        if "/" in tok:
            declared.add(tok)

    problems: list[str] = []

    # 1) 指针指向不存在的文件
    for rel in sorted(declared):
        if not (ROOT / rel).exists():
            problems.append(f"指针失效：{rel} 不存在")

    # 2) 项目里存在但没登记的文件
    for folder, exts in SCAN.items():
        base = ROOT / folder
        if not base.is_dir():
            continue
        for f in sorted(base.iterdir()):
            if not f.is_file() or f.suffix not in exts or f.name in IGNORE_NAME:
                continue
            rel = f"{folder}/{f.name}"
            if rel not in declared and f.name not in text:
                problems.append(f"未登记：{rel}")

    # 3) 临时文件残留
    cache = ROOT / "data" / "cache"
    if cache.is_dir():
        for f in sorted(cache.glob("_tmp_*")):
            problems.append(f"临时文件残留：{f.relative_to(ROOT).as_posix()}")

    print(f"INDEX: {len(declared)} 个指针 / 扫描 {sum(len(list((ROOT / d).glob('*'))) for d in SCAN if (ROOT / d).is_dir())} 个文件")
    if not problems:
        print("OK: 无失效指针、无漏登记、无临时残留")
        return 0
    print(f"发现 {len(problems)} 个问题（最多显示 15 条）：")
    for p in problems[:15]:
        print(" -", p)
    if len(problems) > 15:
        print(f" ... 另有 {len(problems) - 15} 条")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
