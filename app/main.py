# -*- coding: utf-8 -*-
"""桌面窗口启动器（pywebview）"""
import os
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import server  # noqa: E402


def open_window(url):
    import webview
    webview.create_window("短线助手", url, width=1280, height=860, min_size=(1000, 700))
    webview.start()


if __name__ == "__main__":
    port = 8800
    t = threading.Thread(target=server.serve, args=(port,), daemon=True)
    t.start()
    time.sleep(0.8)
    open_window(f"http://127.0.0.1:{port}")
