#!/usr/bin/env python3
"""【开发用】假的音多「电脑扫码登录」服务：按局域网登录协议返回假数据，并在 Bonjour 上公布，给一键签自测用。

  python3 scripts/mock_yinduo_login.py                 自动模式：出码几秒后变「已扫码」，再过几秒「已登录」
  python3 scripts/mock_yinduo_login.py --manual        手动模式：用下面的 /mock/* 接口推进状态
  python3 scripts/mock_yinduo_login.py --name 测试机 --port 8899 --no-bonjour

协议（和音多端一致，双方不各改各的）：
  Bonjour  _yinduo-login._tcp，实例名「音多-<手机名>」，TXT v=1、build=<build号>；默认 8899，被占用就随机端口
  GET  /api/info
  POST /api/qr                {"platform":"qq","channel":"qq|wechat|qqmusic"}
  GET  /api/qr/poll?platform=&token=
  POST /api/qishui/sms/send   {"phone":"..."}
  POST /api/qishui/sms/login  {"phone":"...","code":"..."}
测试用的额外接口（只有 mock 有）：
  POST /mock/scan?platform=   把当前二维码标成已扫码
  POST /mock/confirm?platform= 已扫码 → 已登录
  POST /mock/expire?platform= 让当前二维码过期
  POST /mock/reset            全部退出登录
汽水短信：验证码 123456 能登录，其他返回错误码 1002。
Bonjour：装了 zeroconf（pip install zeroconf）就用它；没装时 macOS 用系统自带的 dns-sd。
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PLATFORMS = [("qishui", "汽水"), ("netease", "网易云"), ("qq", "QQ"), ("kugou", "酷狗"), ("bodian", "波点")]
NICK = {"qishui": "汽水听众", "netease": "云村村民", "qq": "QQ 乐迷", "kugou": "酷狗小白", "bodian": "波点用户"}
CHANNEL_NICK = {"wechat": "微信乐迷", "qqmusic": "QQ音乐会员"}
# 酷狗走 image 字段（手机端直接给 PNG），其他走 payload（电脑端自己画二维码），两条路径都能测到
IMAGE_PLATFORMS = {"kugou"}

ARGS = None
LOCK = threading.Lock()
STATE = {pid: {"loggedIn": False, "nickname": None, "token": None, "created": 0.0, "expires": 0.0,
               "scanned": 0.0, "manual": None, "channel": ""} for pid, _ in PLATFORMS}
SMS = {"phone": "", "sent": 0.0}


def _png(text: str) -> str:
    """有 segno 就画真二维码，没有就给一张 1×1 的占位图"""
    try:
        import segno
        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="png", scale=6, border=2)
        return base64.b64encode(buf.getvalue()).decode()
    except ImportError:
        return ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def info() -> dict:
    with LOCK:
        return {"app": "音多", "build": ARGS.build, "device": ARGS.name,
                "platforms": [{"id": pid, "name": name, "loggedIn": STATE[pid]["loggedIn"], "nickname": STATE[pid]["nickname"]}
                              for pid, name in PLATFORMS]}


def new_qr(platform: str, channel: str) -> dict:
    if platform not in STATE:
        return {"ok": False, "message": "不支持的平台：" + platform, "code": 1001}
    now = time.time()
    tok = secrets.token_hex(8)
    ch = channel if platform == "qq" and channel in ("qq", "wechat", "qqmusic") else ""
    with LOCK:
        s = STATE[platform]
        s.update(token=tok, created=now, expires=now + ARGS.expire, scanned=0.0, manual=None, channel=ch)
    payload = f"https://example.invalid/yinduo-mock/{platform}{'/' + ch if ch else ''}?t={tok}"
    if platform in IMAGE_PLATFORMS:
        return {"token": tok, "payload": None, "image": _png(payload), "expiresAt": int(now + ARGS.expire)}
    return {"token": tok, "payload": payload, "image": None, "expiresAt": int(now + ARGS.expire)}


def poll(platform: str, token: str) -> dict:
    with LOCK:
        s = STATE.get(platform)
        if not s:
            return {"state": "error", "nickname": None, "message": "不支持的平台", "code": 1001}
        if s["loggedIn"]:
            return {"state": "loggedIn", "nickname": s["nickname"], "message": None}
        if not token or token != s["token"]:
            return {"state": "expired", "nickname": None, "message": "二维码已失效"}
        now = time.time()
        if s["manual"] == "expired" or (not s["scanned"] and now >= s["expires"]):
            return {"state": "expired", "nickname": None, "message": "二维码已过期"}
        if not ARGS.manual:
            if not s["scanned"] and now - s["created"] >= ARGS.scan_after:
                s["scanned"] = now
            if s["scanned"] and now - s["scanned"] >= ARGS.login_after:
                s["manual"] = "confirm"
        if s["manual"] == "confirm":
            nick = CHANNEL_NICK.get(s["channel"], NICK[platform])
            s.update(loggedIn=True, nickname=nick, token=None)
            return {"state": "loggedIn", "nickname": nick, "message": None}
        if s["scanned"]:
            return {"state": "scanned", "nickname": None, "message": "已扫码，请在手机上确认"}
        return {"state": "waiting", "nickname": None, "message": None}


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        if ARGS.verbose:
            sys.stderr.write("[mock] " + fmt % a + "\n")

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except ValueError:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/info":
            return self._json(info())
        if u.path == "/api/qr/poll":
            return self._json(poll(q.get("platform", ""), q.get("token", "")))
        self._json({"ok": False, "message": "not found", "code": 404}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        b = self._body()
        if u.path == "/api/qr":
            r = new_qr(str(b.get("platform", "")), str(b.get("channel", "")))
            return self._json(r, 200 if r.get("token") else 400)
        if u.path == "/api/qishui/sms/send":
            phone = str(b.get("phone", ""))
            if not (phone.isdigit() and len(phone) == 11 and phone.startswith("1")):
                return self._json({"ok": False, "message": "手机号格式不对", "code": 1003})
            SMS.update(phone=phone, sent=time.time())
            return self._json({"ok": True, "retry": 60})
        if u.path == "/api/qishui/sms/login":
            if str(b.get("phone")) != SMS["phone"] or not SMS["sent"]:
                return self._json({"state": "error", "nickname": None, "message": "请先获取验证码", "code": 1004})
            if str(b.get("code")) != "123456":
                return self._json({"state": "error", "nickname": None, "message": "验证码不对", "code": 1002})
            with LOCK:
                STATE["qishui"].update(loggedIn=True, nickname="汽水 " + SMS["phone"][-4:], token=None)
            return self._json({"state": "loggedIn", "nickname": STATE["qishui"]["nickname"], "message": None})
        if u.path.startswith("/mock/"):
            act, p = u.path[6:], q.get("platform", "")
            with LOCK:
                if act == "reset":
                    for s in STATE.values():
                        s.update(loggedIn=False, nickname=None, token=None, manual=None, scanned=0.0)
                    return self._json({"ok": True})
                if p not in STATE:
                    return self._json({"ok": False, "message": "platform?"}, 400)
                if act == "scan":
                    STATE[p]["scanned"] = time.time()
                elif act == "confirm":
                    STATE[p]["scanned"] = STATE[p]["scanned"] or time.time()
                    STATE[p]["manual"] = "confirm"
                elif act == "expire":
                    STATE[p]["manual"] = "expired"
                else:
                    return self._json({"ok": False}, 404)
            return self._json({"ok": True})
        self._json({"ok": False, "message": "not found", "code": 404}, 404)


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def advertise(port: int):
    """返回一个停止函数"""
    inst = "音多-" + ARGS.name
    try:
        from zeroconf import ServiceInfo, Zeroconf
        ip = _lan_ip()
        zc = Zeroconf()
        si = ServiceInfo("_yinduo-login._tcp.local.", f"{inst}._yinduo-login._tcp.local.",
                         addresses=[socket.inet_aton(ip)], port=port,
                         properties={"v": "1", "build": ARGS.build}, server=f"yinduo-mock-{secrets.token_hex(3)}.local.")
        zc.register_service(si)
        print(f"Bonjour（zeroconf）：{inst} → {ip}:{port}")
        return lambda: (zc.unregister_service(si), zc.close())
    except ImportError:
        pass
    if shutil.which("dns-sd"):
        p = subprocess.Popen(["dns-sd", "-R", inst, "_yinduo-login._tcp", "local", str(port), "v=1", f"build={ARGS.build}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"Bonjour（dns-sd）：{inst} 端口 {port}")
        return p.terminate
    print("⚠️ 没有 zeroconf 也没有 dns-sd，不做 Bonjour 公布（一键签会靠扫 8899 端口找到）")
    return lambda: None


def main():
    global ARGS
    ap = argparse.ArgumentParser(description="假的音多局域网登录服务")
    ap.add_argument("--name", default="测试手机")
    ap.add_argument("--build", default="95")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--manual", action="store_true", help="不自动推进状态，用 /mock/* 接口控制")
    ap.add_argument("--scan-after", type=float, default=6, help="自动模式：出码多少秒后变已扫码")
    ap.add_argument("--login-after", type=float, default=4, help="自动模式：已扫码多少秒后变已登录")
    ap.add_argument("--expire", type=float, default=120, help="二维码有效期（秒）")
    ap.add_argument("--logged-in", default="", help="启动时就已登录的平台，逗号分隔，如 netease,kugou")
    ap.add_argument("--no-bonjour", action="store_true")
    ap.add_argument("--lifetime", type=float, default=600, help="多少秒后自动关闭（和音多一样默认 10 分钟）")
    ap.add_argument("-v", "--verbose", action="store_true")
    ARGS = ap.parse_args()
    for pid in filter(None, ARGS.logged_in.split(",")):
        if pid in STATE:
            STATE[pid].update(loggedIn=True, nickname=NICK[pid])
    def _port_free(p: int) -> bool:
        # macOS 上别的程序只绑了局域网 IP 时，0.0.0.0 仍能绑上，但外面的请求会进别人那里：先连一下
        try:
            with socket.create_connection((_lan_ip(), p), timeout=0.3):
                return False
        except OSError:
            return True

    try:
        if not _port_free(ARGS.port):
            raise OSError("in use")
        srv = ThreadingHTTPServer(("0.0.0.0", ARGS.port), H)
    except OSError:
        srv = ThreadingHTTPServer(("0.0.0.0", 0), H)     # 端口被占：系统随便给一个，以 Bonjour 公布的为准
    port = srv.server_address[1]
    stop = (lambda: None) if ARGS.no_bonjour else advertise(port)
    print(f"音多 mock 登录服务：http://{_lan_ip()}:{port}  （{'手动' if ARGS.manual else '自动'}模式，{int(ARGS.lifetime)} 秒后关闭）", flush=True)
    threading.Timer(ARGS.lifetime, srv.shutdown).start()
    import signal
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop()
        print("已关闭")
        import os
        os._exit(0)


if __name__ == "__main__":
    main()
