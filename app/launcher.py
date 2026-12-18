# -*- coding: utf-8 -*-
"""桌面启动器：先出窗口（加载页），后台启动服务后再载入页面"""
import json
import os
import sys
import threading
import time
import webbrowser

DEFAULT_HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOADING = """<html><head><meta charset="utf-8"><style>
html,body{height:100%;margin:0;background:#0b0f14;color:#dbe4ee;
font-family:"Microsoft YaHei",system-ui;display:flex;align-items:center;justify-content:center}
.box{text-align:center}.t{font-size:15px;letter-spacing:2px}.s{color:#7d8b9d;font-size:12px;margin-top:10px}
.dot{display:inline-block;width:6px;height:6px;border-radius:50%;background:#3b82f6;margin:0 3px;animation:b 1s infinite}
.dot:nth-child(2){animation-delay:.2s}.dot:nth-child(3){animation-delay:.4s}
@keyframes b{0%,80%,100%{opacity:.2}40%{opacity:1}}
</style></head><body><div class="box"><div class="t">短线助手</div>
<div class="s"><span class="dot"></span><span class="dot"></span><span class="dot"></span> 正在启动数据服务…</div></div></body></html>"""


def resolve_home() -> str:
    for key in ("STOCK_HOME", "SA_HOME"):
        env = os.environ.get(key)
        if env and os.path.isdir(env):
            return env
    base = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else __file__)
    cfg = os.path.join(base, "config.json")
    if os.path.exists(cfg):
        try:
            with open(cfg, encoding="utf-8") as f:
                p = json.load(f).get("home")
            if p and os.path.isdir(p):
                return p
        except Exception:
            pass
    return DEFAULT_HOME


HOME = resolve_home()
os.environ["STOCK_HOME"] = HOME
PORT = int(os.environ.get("STOCK_PORT", "8800"))

if getattr(sys, "frozen", False):
    try:
        _log = open(os.path.join(HOME, "db", "app_gui.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = _log
        sys.stderr = _log
    except Exception:
        pass


def _port_open(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _force_show(title: str = "短线助手", tries: int = 160, interval: float = 0.25):
    """兜底：以隐藏方式启动（如 VBS 的 Run(...,0)、计划任务）时，
    窗口会继承 SW_HIDE 而永不显示。这里轮询本进程的顶层窗口并强制显示。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        pid = os.getpid()
        buf = ctypes.create_unicode_buffer(256)
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lparam):
            wpid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value == pid:
                user32.GetWindowTextW(hwnd, buf, 256)
                if buf.value == title:
                    found.append(hwnd)
                    return False
            return True

        for _ in range(tries):
            found.clear()
            user32.EnumWindows(_cb, 0)
            if found:
                user32.ShowWindow(found[0], 9)  # SW_RESTORE
                user32.ShowWindow(found[0], 5)  # SW_SHOW
                user32.SetForegroundWindow(found[0])
                return
            time.sleep(interval)
    except Exception as e:  # noqa: BLE001
        print("[show] 兜底显示失败", e)


def boot(win):
    t0 = time.time()
    sys.path.insert(0, os.path.join(HOME, "scripts"))
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        if _port_open(PORT):
            print(f"[boot] 端口 {PORT} 已有实例在跑，直接复用")
        else:
            import server
            threading.Thread(target=server.serve, args=(PORT,), daemon=True).start()
        for _ in range(60):
            time.sleep(0.25)
            try:
                import urllib.request
                urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/today", timeout=1)
                break
            except Exception:
                pass
        win.load_url(f"http://127.0.0.1:{PORT}")
        print(f"[boot] ready in {time.time()-t0:.1f}s")
    except Exception as e:  # noqa: BLE001
        print("[boot] FAIL", e)
        import traceback
        traceback.print_exc()
        webbrowser.open(f"http://127.0.0.1:{PORT}")


def main():
    try:
        import webview
    except Exception as e:  # noqa: BLE001
        print("pywebview 不可用，直接用浏览器：", e)
        import server  # noqa: F401
        threading.Thread(target=server.serve, args=(PORT,), daemon=True).start()
        webbrowser.open(f"http://127.0.0.1:{PORT}")
        while True:
            time.sleep(3600)
        return
    win = webview.create_window("短线助手", html=LOADING, width=1320, height=880,
                                min_size=(1000, 700), background_color="#0b0f14")
    threading.Thread(target=boot, args=(win,), daemon=True).start()
    threading.Thread(target=_force_show, daemon=True).start()
    webview.start()


if __name__ == "__main__":
    main()
