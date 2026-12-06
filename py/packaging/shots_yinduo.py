"""【开发用】音多账号登录：在真的一键签窗口（pywebview）里走一遍，配合 scripts/mock_yinduo_login.py --manual。

  python3 ../scripts/mock_yinduo_login.py --manual &          # 先起假服务（会在 Bonjour 上公布）
  cd py && ONETAP_DATA_DIR=<临时目录> python3 packaging/shots_yinduo.py <输出目录>

流程：打开「我的手机」→ 点「音多账号登录」→ 自动发现 → 出码 → QQ 切微信 → 已扫码 → 已登录 → 汽水手机号登录 → 全部完成。
每一步截一张窗口图（macOS 用 WKWebView 自己的快照，锁屏也能截；Windows 用 PrintWindow 只截本窗口，需要 pillow）。
模拟「装完音多自动弹出」：带 --after 时不点按钮，直接推 yinduo_login 事件（和安装成功时一样）。
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import webview  # noqa: E402
from app import webui  # noqa: E402

OUT = Path(next((a for a in sys.argv[1:] if not a.startswith("--")), "shots-yinduo")).resolve()
OUT.mkdir(parents=True, exist_ok=True)
AFTER = "--after" in sys.argv
TITLE = "一键签 音多登录自测"
HTML = Path(__file__).resolve().parent.parent / "app" / "web" / "index.html"
_no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
results = []


def mock(addr, path):
    _no_proxy.open(urllib.request.Request(addr + path, data=b"{}", method="POST"), timeout=5).read()


def _snap_mac(win, p):
    """锁屏时 screencapture 只截得到空窗口：用 WKWebView 自己的 takeSnapshot 截网页内容"""
    from AppKit import NSBitmapImageRep, NSPNGFileType
    from PyObjCTools import AppHelper
    from webview.platforms.cocoa import BrowserView
    wv = BrowserView.instances[win.uid].webview
    done = threading.Event()
    box = {}

    def handler(img, err):
        if img is not None:
            rep = NSBitmapImageRep.imageRepWithData_(img.TIFFRepresentation())
            box["png"] = bytes(rep.representationUsingType_properties_(NSPNGFileType, {}))
        box["err"] = err
        done.set()

    AppHelper.callAfter(lambda: wv.takeSnapshotWithConfiguration_completionHandler_(None, handler))
    if not done.wait(10) or "png" not in box:
        raise RuntimeError(f"snapshot failed: {box.get('err')}")
    p.write_bytes(box["png"])


def _snap_win(p):
    """Windows：按标题找到窗口，用 PrintWindow(PW_RENDERFULLCONTENT) 截客户区，被别的窗口挡住也截得到"""
    import ctypes
    from ctypes import wintypes
    from PIL import Image
    u32, g32 = ctypes.windll.user32, ctypes.windll.gdi32
    hwnd = u32.FindWindowW(None, TITLE)
    if not hwnd:
        raise RuntimeError("window not found")
    rc = wintypes.RECT()
    u32.GetClientRect(hwnd, ctypes.byref(rc))
    w, h = rc.right - rc.left, rc.bottom - rc.top
    hdc = u32.GetDC(hwnd)
    mdc = g32.CreateCompatibleDC(hdc)
    bmp = g32.CreateCompatibleBitmap(hdc, w, h)
    g32.SelectObject(mdc, bmp)
    ok = u32.PrintWindow(hwnd, mdc, 3)            # PW_CLIENTONLY | PW_RENDERFULLCONTENT

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]
    bi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    buf = ctypes.create_string_buffer(w * h * 4)
    g32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    g32.DeleteObject(bmp)
    g32.DeleteDC(mdc)
    u32.ReleaseDC(hwnd, hdc)
    if not ok:
        raise RuntimeError("PrintWindow failed")
    Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1).convert("RGB").save(p)


def shot(win, name):
    time.sleep(0.6)
    # 截图里不能出现真实账号：底栏 Apple ID 换成示例
    js(win, "(() => { const a = document.getElementById('acct'); if (a) a.innerHTML = 'Apple ID：example@icloud.com'; const d = document.getElementById('devtext'); if (d && d.textContent.startsWith('已连接')) d.textContent = '已连接：示例 iPhone（Wi‑Fi）'; })()")
    p = OUT / f"{len(results) + 1:02d}-{name}.png"
    try:
        if sys.platform == "darwin":
            _snap_mac(win, p)
        else:
            _snap_win(p)
    except Exception as e:  # noqa: BLE001
        print("  截图失败", name, e)
        p = None
    results.append((name, str(p) if p else ""))
    print("📸", name, p, flush=True)


def js(win, code):
    return win.evaluate_js(code)


def wait(win, cond, timeout=30, what=""):
    end = time.time() + timeout
    while time.time() < end:
        if js(win, f"!!({cond})"):
            return True
        time.sleep(0.3)
    raise TimeoutError("等不到：" + (what or cond))


def flow(win):
    try:
        time.sleep(2)
        js(win, "window.dispatchEvent(new Event('pywebviewready'))") if not js(win, "!!window.pywebview") else None
        time.sleep(1.5)
        if AFTER:
            win_api.push("yinduo_login", {"device": "测试手机"})
        else:
            js(win, "showTab('mine')")
            time.sleep(0.8)
            shot(win, "工具区入口")
            js(win, "openYinduo(false)")
        wait(win, "document.querySelector('#ydBody .ydtip')", 10)
        shot(win, "找手机")
        wait(win, "YD.phase === 'panel'", 40, "发现手机")
        addr = js(win, "YD.addr")
        print("  发现并连上：", addr, js(win, "YD.device"))
        mock(addr, "/mock/reset")                       # mock 会保留上一轮的登录状态，重来一遍
        js(win, f"ydConnect({json.dumps(addr)})")
        time.sleep(1)
        wait(win, "['qishui','netease','qq','kugou','bodian'].every(k => YD.p[k].loggedIn || YD.p[k].image)", 20, "五家出码")
        shot(win, "五家出码")
        js(win, "ydChannel('wechat')")
        wait(win, "YD.p.qq.channel === 'wechat' && YD.p.qq.image && YD.p.qq.token", 10)
        mock(addr, "/mock/scan?platform=netease")
        mock(addr, "/mock/scan?platform=qq")
        wait(win, "YD.p.netease.state === 'scanned' && YD.p.qq.state === 'scanned'", 10, "已扫码")
        shot(win, "已扫码")
        mock(addr, "/mock/confirm?platform=netease")
        mock(addr, "/mock/confirm?platform=qq")
        mock(addr, "/mock/expire?platform=kugou")
        wait(win, "YD.p.netease.loggedIn && YD.p.qq.loggedIn", 10, "已登录")
        shot(win, "已登录两家")
        # 汽水：手机号登录（先输错验证码看红字错误码，再输对）
        js(win, "ydQishuiMode('sms')")
        js(win, "YD.sms.phone='13800000000'; renderYdSms(); ydSmsSend()")
        wait(win, "YD.sms.left > 0", 10, "验证码倒计时")
        js(win, "YD.sms.code='000000'; renderYdSms(); ydSmsLogin()")
        wait(win, "YD.sms.err.includes('错误码')", 10, "错误码")
        shot(win, "汽水手机号登录_验证码错误")
        js(win, "YD.sms.code='123456'; renderYdSms(); ydSmsLogin()")
        wait(win, "YD.p.qishui.loggedIn", 10)
        for k in ("kugou", "bodian"):
            mock(addr, f"/mock/confirm?platform={k}")
        wait(win, "!!document.querySelector('.ydall')", 15, "全部完成")
        shot(win, "全部完成")
        print("RESULT", json.dumps({"ok": True, "addr": addr, "shots": results}, ensure_ascii=False), flush=True)
    except Exception as e:  # noqa: BLE001
        shot(win, "失败现场")
        print("RESULT", json.dumps({"ok": False, "error": repr(e), "shots": results}, ensure_ascii=False), flush=True)
    finally:
        time.sleep(0.5)
        win.destroy()


win_api = webui.Api()
win = webview.create_window(TITLE, url=str(HTML), js_api=win_api, width=int(os.environ.get('YD_W', 900)), height=int(os.environ.get('YD_H', 640)), background_color="#111214")
win_api._window = win
webview.start(lambda w: threading.Thread(target=flow, args=(w,), daemon=True).start(), win)
