# -*- coding: utf-8 -*-
"""
长期记忆管理：文件是真相，SQLite FTS5 只做检索索引。

用法：
    python mem.py show                          # 打印 MEMORY.md
    python mem.py note "今天验证了X"             # 追加 journal
    python mem.py search 封单比                  # 全库检索
    python mem.py rebuild                       # 重建检索索引
    python mem.py stats                         # 各文件行数/条目数
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEM_DIR = os.path.join(BASE, "memory")
FILES = ["MEMORY.md", "models.md", "patterns.md", "journal.md", "decisions.md"]
IDX = os.path.join(MEM_DIR, "index.sqlite")


def _read(name: str) -> str:
    p = os.path.join(MEM_DIR, name)
    return open(p, encoding="utf-8").read() if os.path.exists(p) else ""


def show():
    print(_read("MEMORY.md"))


def note(text: str):
    p = os.path.join(MEM_DIR, "journal.md")
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(p, "a", encoding="utf-8") as f:
        f.write(f"\n## {ts} 记录\n\n- {text}\n")
    print(f"已追加到 journal.md：{text}")
    rebuild(quiet=True)


def rebuild(quiet: bool = False):
    con = sqlite3.connect(IDX)
    con.execute("DROP TABLE IF EXISTS mem_fts")
    # trigram 分词：中文按 3 字滑窗，支持子串检索
    con.execute("CREATE VIRTUAL TABLE mem_fts USING fts5(path, lineno, text, tokenize='trigram')")
    rows = []
    for name in FILES:
        content = _read(name)
        for i, line in enumerate(content.splitlines(), 1):
            if line.strip():
                rows.append((name, i, line.strip()))
    con.executemany("INSERT INTO mem_fts(path, lineno, text) VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    if not quiet:
        print(f"索引已重建：{len(rows)} 行")


def search(kw: str, limit: int = 20):
    if not os.path.exists(IDX):
        rebuild(quiet=True)
    con = sqlite3.connect(IDX)
    try:
        cur = con.execute(
            "SELECT path, lineno, text FROM mem_fts WHERE mem_fts MATCH ? LIMIT ?",
            (f'"{kw}"', limit))
        rows = cur.fetchall()
    except sqlite3.OperationalError:
        rows = []
    if not rows:
        # 回退 LIKE（trigram 对 <3 字查询无效）
        for name in FILES:
            for i, line in enumerate(_read(name).splitlines(), 1):
                if kw in line:
                    rows.append((name, i, line.strip()))
                    if len(rows) >= limit:
                        break
    con.close()
    if not rows:
        print(f"未找到「{kw}」")
        return
    for p, ln, txt in rows:
        print(f"{p}:{ln}  {txt[:160]}")


def stats():
    for name in FILES:
        c = _read(name)
        entries = len(re.findall(r"^##+ ", c, re.M))
        print(f"{name:14s} {len(c.splitlines()):5d} 行  {entries:3d} 条目")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd = sys.argv[1]
    if cmd == "show":
        show()
    elif cmd == "note":
        note(" ".join(sys.argv[2:]))
    elif cmd == "search":
        search(" ".join(sys.argv[2:]))
    elif cmd == "rebuild":
        rebuild()
    elif cmd == "stats":
        stats()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
