"""一键签 · 音多账号登录（局域网，电脑上直接出二维码）

音多在手机上打开「电脑扫码登录」页时，会在局域网起一个小 HTTP 服务并用 Bonjour 公布：
  服务类型 _yinduo-login._tcp，实例名「音多-<手机名>」，TXT：v=1、build=<build号>，默认端口 8899
一键签这边：找到手机 → 调它的接口拿各家登录二维码 → 在窗口里显示 → 轮询状态。
登录凭证只留在手机上，这个接口只给二维码和状态。

找手机不用 zeroconf 库（它带按架构编译的扩展，Mac 通用包和 Windows 包都要额外处理）：
- 标准库发 mDNS 查询（legacy unicast：从随机端口发，手机直接回给我们，不用占 5353）
- 同时扫本网段 8899 端口、请求 /api/info 认一下，路由器不转发组播时也能找到
- 都找不到就让用户手动填地址（手机页面上会显示）
"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import random
import select
import socket
import struct
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SERVICE = "_yinduo-login._tcp.local"
DEFAULT_PORT = 8899
BUNDLE_ID = "me.rrmm.pondlab"
PLATFORMS = [("qishui", "汽水"), ("netease", "网易云"), ("qq", "QQ"), ("kugou", "酷狗"), ("bodian", "波点")]
QQ_CHANNELS = ("qq", "wechat", "qqmusic")
MDNS_ADDR = ("224.0.0.251", 5353)


class YinduoError(Exception):
    def __init__(self, message: str, code=None):
        super().__init__(message)
        self.code = code


def is_yinduo(bundle_id: str) -> bool:
    """免费 Apple ID 签名后包名会带团队后缀，原包名前缀对上就算"""
    return bool(bundle_id) and (bundle_id == BUNDLE_ID or bundle_id.startswith(BUNDLE_ID + "."))


# MARK: 地址

def normalize(addr: str) -> str:
    """「192.168.1.5」「192.168.1.5:8899」「http://192.168.1.5:8899/」→ http://host:port"""
    a = str(addr or "").strip()
    if not a:
        raise YinduoError("请填手机上显示的地址")
    if "://" in a:
        scheme, _, a = a.partition("://")
        if scheme.lower() != "http":
            raise YinduoError("地址要以 http:// 开头，或者只填 IP 和端口")
    a = a.split("/", 1)[0]
    host, port = a, DEFAULT_PORT
    if a.startswith("["):                       # [IPv6]:port
        host, _, rest = a[1:].partition("]")
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
        host = f"[{host}]"
    elif a.count(":") == 1:
        host, _, p = a.partition(":")
        if not p.isdigit():
            raise YinduoError("端口不对：" + p)
        port = int(p)
    if not host or not (0 < port < 65536):
        raise YinduoError("地址格式不对：" + str(addr))
    return f"http://{host}:{port}"


# MARK: HTTP（局域网直连，不走系统代理）

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _call(base: str, path: str, body: dict | None = None, timeout: float = 6) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method="POST" if data is not None else "GET",
                                 headers={"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"})
    try:
        with _opener.open(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read() or b""
        try:
            j = json.loads(raw.decode("utf-8"))
            msg = j.get("message") or j.get("error") or f"HTTP {e.code}"
            raise YinduoError(str(msg), j.get("code", e.code)) from None
        except (ValueError, AttributeError):
            raise YinduoError(f"手机返回 HTTP {e.code}", e.code) from None
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise YinduoError("连不上手机：音多的登录页可能已关闭（10 分钟会自动关），或手机和电脑不在同一个 Wi‑Fi"
                          + (f"（{reason}）" if reason else ""), "network") from None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise YinduoError("手机返回的内容看不懂（不是音多？）", "bad_json") from None


def info(base: str, timeout: float = 4) -> dict:
    j = _call(base, "/api/info", timeout=timeout)
    if not isinstance(j, dict) or j.get("app") != "音多" or not isinstance(j.get("platforms"), list):
        raise YinduoError("这个地址不是音多的登录服务", "not_yinduo")
    return j


def qr(base: str, platform: str, channel: str = "") -> dict:
    body = {"platform": platform}
    if platform == "qq":
        body["channel"] = channel if channel in QQ_CHANNELS else "qq"
    j = _call(base, "/api/qr", body)
    if j.get("ok") is False or not j.get("token"):
        raise YinduoError(j.get("message") or "手机没给二维码", j.get("code"))
    img = j.get("image") or ""
    if img:
        src = img if img.startswith("data:") else "data:image/png;base64," + img
    elif j.get("payload"):
        src = qr_data_uri(j["payload"])
    else:
        raise YinduoError("手机返回的二维码是空的", "empty_qr")
    return {"token": j["token"], "image": src, "expiresAt": j.get("expiresAt") or 0}


def poll(base: str, platform: str, token: str) -> dict:
    from urllib.parse import urlencode
    return _state(_call(base, "/api/qr/poll?" + urlencode({"platform": platform, "token": token})))


def sms_send(base: str, phone: str) -> dict:
    j = _call(base, "/api/qishui/sms/send", {"phone": str(phone).strip()})
    if not j.get("ok"):
        raise YinduoError(j.get("message") or "验证码没发出去", j.get("code"))
    return {"retry": int(j.get("retry") or 60)}


def sms_login(base: str, phone: str, code: str) -> dict:
    return _state(_call(base, "/api/qishui/sms/login", {"phone": str(phone).strip(), "code": str(code).strip()}))


def _state(j: dict) -> dict:
    st = j.get("state")
    if st not in ("waiting", "scanned", "expired", "loggedIn", "error"):
        st = "error"
    return {"state": st, "nickname": j.get("nickname"), "message": j.get("message"), "code": j.get("code")}


def qr_data_uri(payload: str) -> str:
    """把字符串画成二维码 PNG（segno：纯 Python，Mac / Windows 打包都不用额外处理）"""
    import segno
    buf = io.BytesIO()
    segno.make(payload, error="m", micro=False).save(buf, kind="png", scale=8, border=2, dark="#000", light="#fff")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


# MARK: 找手机：mDNS

def _qname(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        b = label.encode("utf-8")
        out += bytes([len(b)]) + b
    return out + b"\0"


def _query(qid: int, questions: list[tuple[str, int]]) -> bytes:
    pkt = struct.pack("!HHHHHH", qid, 0, len(questions), 0, 0, 0)
    for name, qtype in questions:
        pkt += _qname(name) + struct.pack("!HH", qtype, 1)
    return pkt


def _read_name(buf: bytes, off: int) -> tuple[str, int]:
    labels, jumped, end, hops = [], False, off, 0
    while True:
        if off >= len(buf) or hops > 40:
            raise ValueError("bad name")
        n = buf[off]
        if n & 0xC0 == 0xC0:
            ptr = ((n & 0x3F) << 8) | buf[off + 1]
            if not jumped:
                end = off + 2
            off, jumped, hops = ptr, True, hops + 1
            continue
        if n == 0:
            if not jumped:
                end = off + 1
            break
        labels.append(buf[off + 1:off + 1 + n].decode("utf-8", "replace"))
        off += 1 + n
    return ".".join(labels), end


def _parse(buf: bytes) -> list[tuple]:
    """返回 [(name, type, rdata解析结果)]；只认 PTR / SRV / TXT / A"""
    _, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", buf[:12])
    if not flags & 0x8000:            # 不是回复
        return []
    off = 12
    for _ in range(qd):
        _, off = _read_name(buf, off)
        off += 4
    out = []
    for _ in range(an + ns + ar):
        name, off = _read_name(buf, off)
        rtype, _, _, rdlen = struct.unpack("!HHIH", buf[off:off + 10])
        off += 10
        rd = buf[off:off + rdlen]
        if rtype == 12:
            out.append((name, 12, _read_name(buf, off)[0]))
        elif rtype == 33 and rdlen >= 7:
            out.append((name, 33, (struct.unpack("!H", rd[4:6])[0], _read_name(buf, off + 6)[0])))
        elif rtype == 16:
            kv, i = {}, 0
            while i < len(rd):
                n = rd[i]
                s = rd[i + 1:i + 1 + n].decode("utf-8", "replace")
                k, _, v = s.partition("=")
                if k:
                    kv[k.lower()] = v
                i += 1 + n
            out.append((name, 16, kv))
        elif rtype == 1 and rdlen == 4:
            out.append((name, 1, socket.inet_ntoa(rd)))
        off += rdlen
    return out


def _local_ips() -> list[str]:
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 53))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(i[4][0])
    except OSError:
        pass
    out = []
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_private and not a.is_loopback and not ip.startswith(("198.18.", "169.254.")):
            out.append(ip)
    return out


def mdns_browse(timeout: float = 2.5) -> list[dict]:
    """返回 [{name, host, port, build, v}]（host 优先用 A 记录，没有就用回包来源地址）"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    sock.bind(("", 0))
    ifaces = _local_ips() or [""]
    qid = random.randint(1, 0xFFFF)

    def send(questions):
        pkt = _query(qid, questions)
        for ip in ifaces:
            try:
                if ip:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                sock.sendto(pkt, MDNS_ADDR)
            except OSError:
                pass

    inst: dict[str, dict] = {}       # 实例全名 → 信息
    addrs: dict[str, str] = {}       # 主机名 → IP
    end = time.monotonic() + timeout
    next_send, sends = 0.0, 0
    try:
        while True:
            now = time.monotonic()
            if now >= end:
                break
            if now >= next_send and sends < 3:
                qs = [(SERVICE, 12)]
                for full, d in inst.items():           # 只拿到 PTR 的，补问 SRV / TXT
                    if not d.get("port"):
                        qs += [(full, 33), (full, 16)]
                send(qs)
                sends += 1
                next_send = now + 0.7
            r, _, _ = select.select([sock], [], [], min(0.2, max(0.0, end - now)))
            if not r:
                continue
            try:
                buf, src = sock.recvfrom(9000)
                recs = _parse(buf)
            except (OSError, ValueError, struct.error, IndexError):
                continue
            for name, rtype, val in recs:
                if rtype == 12 and name.lower() == SERVICE.lower():
                    inst.setdefault(val, {"src": src[0]})
                elif rtype == 33 and name.lower().endswith("." + SERVICE.lower()):
                    d = inst.setdefault(name, {"src": src[0]})
                    d["port"], d["target"] = val
                elif rtype == 16 and name.lower().endswith("." + SERVICE.lower()):
                    inst.setdefault(name, {"src": src[0]})["txt"] = val
                elif rtype == 1:
                    addrs[name.lower()] = val
    finally:
        sock.close()
    out = []
    for full, d in inst.items():
        label = full[: -len(SERVICE) - 1]
        host = addrs.get(str(d.get("target", "")).lower()) or d.get("src")
        txt = d.get("txt") or {}
        out.append({"name": label, "host": host, "port": d.get("port") or DEFAULT_PORT,
                    "build": txt.get("build", ""), "v": txt.get("v", "")})
    return out


# MARK: 找手机：扫网段 8899（组播被路由器挡掉时的兜底）

def _scan_one(host: str):
    try:
        with socket.create_connection((host, DEFAULT_PORT), timeout=0.35):
            pass
    except OSError:
        return None
    try:
        j = info(f"http://{host}:{DEFAULT_PORT}", timeout=2)
        return {"name": "音多-" + str(j.get("device") or host), "host": host, "port": DEFAULT_PORT, "build": str(j.get("build") or "")}
    except YinduoError:
        return None


def scan_subnet() -> list[dict]:
    hosts = []
    for ip in _local_ips():
        net = ipaddress.ip_network(f"{ip}/24", strict=False)
        hosts += [str(h) for h in net.hosts()]
    hosts = list(dict.fromkeys(hosts))
    if not hosts:
        return []
    with ThreadPoolExecutor(64) as ex:
        return [r for r in ex.map(_scan_one, hosts) if r]


def find(timeout: float = 2.5) -> list[dict]:
    """mDNS 和网段扫描同时跑，结果按地址去重，并逐个请求 /api/info 确认能连上"""
    with ThreadPoolExecutor(2) as ex:
        fm = ex.submit(mdns_browse, timeout)
        fs = ex.submit(scan_subnet)
        found = []
        for f, via in ((fm, "bonjour"), (fs, "scan")):
            try:
                for r in f.result():
                    found.append({**r, "via": via})
            except Exception:  # noqa: BLE001
                pass
    seen, out = set(), []
    for r in found:
        if not r.get("host"):
            continue
        base = normalize(f"{r['host']}:{r['port']}")
        if base in seen:
            continue
        seen.add(base)
        try:
            j = info(base, timeout=3)
        except YinduoError as e:
            if r["via"] == "bonjour":
                out.append({**r, "addr": base, "device": r["name"].removeprefix("音多-"), "error": str(e)})
            continue
        out.append({**r, "addr": base, "device": j.get("device") or r["name"].removeprefix("音多-"),
                    "build": str(j.get("build") or r.get("build") or ""),
                    "loggedIn": sum(1 for p in j.get("platforms", []) if p.get("loggedIn"))})
    out.sort(key=lambda r: bool(r.get("error")))        # 能连上的排前面
    return out
