"""特多 U 盘（特斯拉 2026.26.300.12 root 触发盘）—— 一键签内置的 U 盘制作。

自己带 payload/blob/agent（teduo_assets/），直接拼 128MiB LVM 触发镜像；
列 U 盘（只列 USB 外置盘）+ 写盘 + 回读 sha256 校验；二维码（SVG）。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import plistlib
import secrets
import subprocess
import sys
import time
from pathlib import Path

from . import qrcodegen

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
NEED_ADMIN_MSG = "写 U 盘需要管理员权限：点「以管理员身份重新打开」，在弹出的窗口里点「是」，重开后再点写入。"


def has_admin() -> bool:
    """Windows：当前进程是否以管理员身份运行（写物理盘、diskpart 清盘都需要）。其他平台恒为 True。"""
    if not IS_WIN:
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def relaunch_admin() -> bool:
    """Windows：弹一次 UAC，以管理员身份重新打开一键签。成功拉起新实例返回 True。"""
    if not IS_WIN:
        return False
    try:
        params = None if getattr(sys, "frozen", False) else subprocess.list2cmdline(sys.argv)
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
        return int(rc) > 32     # ShellExecute 返回值 > 32 才算成功；用户取消 UAC 是 5
    except Exception:  # noqa: BLE001
        return False

SECTOR = 512
IMG_SIZE = 128 * 1024 * 1024
AGENT_LBA = 131072
TOKEN_LBA = 131088
HDR_LBA = 131584
PAY_LBA = 131585
ASSETS = Path(__file__).resolve().parent / "teduo_assets"
CHIPS = [("amd", "AMD（Ryzen）"), ("atom", "Atom（Intel MCU2）")]


def _run(cmd, timeout=30, inp=None):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, input=inp)
    except Exception as e:  # noqa: BLE001
        class R:
            returncode = -1
            stdout = b""
            stderr = str(e).encode()
        return R()



def _fda_probe() -> dict:
    cands = [
        "~/Library/Application Support/com.apple.TCC/TCC.db",
        "~/Library/Safari",
        "~/Library/Safari/Bookmarks.plist",
        "~/Library/Messages/chat.db",
        "~/Library/Mail",
    ]
    res = {}
    for c in cands:
        p = os.path.expanduser(c)
        try:
            if not os.path.exists(p):
                res[c] = "missing"
                continue
            if os.path.isdir(p):
                os.listdir(p)
            else:
                with open(p, "rb") as f:
                    f.read(16)
            res[c] = True
        except OSError as e:
            res[c] = str(e)[:60]
    return res


def has_fda() -> bool:
    """macOS: 当前进程是否拥有「完全磁盘访问权限」（写 /dev/rdiskN 必需，root 也不行）。
    新版 macOS 连 TCC.db 都读不了（即使有 FDA），所以多探几个受 FDA 保护的位置，任一可读即算有权限。"""
    if not IS_MAC:
        return True
    return any(v is True for v in _fda_probe().values())


def fda_app_path() -> str:
    """让用户加进「完全磁盘访问权限」的那个 app 路径（打包后是 一键签.app；源码跑是 Python.app）。"""
    exe = Path(sys.executable).resolve()
    parts = exe.parts
    for i in range(len(parts), 0, -1):
        if parts[i - 1].endswith(".app"):
            return str(Path(*parts[:i]))
    return str(exe)


def open_fda_settings() -> bool:
    if not IS_MAC:
        return False
    try:
        return subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"], timeout=10).returncode == 0
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------ token / image

def new_token() -> str:
    return secrets.token_hex(16)


def valid_token(t: str) -> bool:
    t = (t or "").strip()
    return 8 <= len(t) <= 64 and all(c.isalnum() or c in "_-" for c in t)


def build_image(chip: str = "amd", token: str = "", fsd: bool = True):
    """拼 128MiB 镜像，返回 (image bytes, meta)。fsd=False 时用不含 fsd-unlock 的 payload。"""
    if chip not in ("amd", "atom"):
        raise ValueError("chip 只能是 amd / atom")
    tok = (token or "").strip()
    if tok and not valid_token(tok):
        raise ValueError("Token 需要 8–64 位字母/数字/_/-")
    raw = bytearray(IMG_SIZE)
    blob = (ASSETS / ("blob_%s.bin" % chip)).read_bytes()
    raw[0:len(blob)] = blob
    agent = (ASSETS / "agent.sh").read_bytes()
    raw[AGENT_LBA * SECTOR:AGENT_LBA * SECTOR + len(agent)] = agent
    if tok:
        tb = tok.encode("ascii")
        raw[TOKEN_LBA * SECTOR:TOKEN_LBA * SECTOR + len(tb)] = tb
    payload = (ASSETS / ("payload.tar.gz" if fsd else "payload_nofsd.tar.gz")).read_bytes()
    hdr = ("PAYLOAD=%d\n" % len(payload)).encode("ascii")
    if PAY_LBA * SECTOR + len(payload) > IMG_SIZE:
        raise ValueError("payload 太大")
    raw[HDR_LBA * SECTOR:HDR_LBA * SECTOR + len(hdr)] = hdr
    raw[PAY_LBA * SECTOR:PAY_LBA * SECTOR + len(payload)] = payload
    sha = hashlib.sha256(raw).hexdigest()
    return bytes(raw), {"image_bytes": len(raw), "sha256": sha, "chip": chip,
                        "payload_bytes": len(payload), "token": bool(tok), "fsd": bool(fsd)}


def qr_svg(text: str, border: int = 4) -> str:
    qr = qrcodegen.QrCode.encode_text(str(text), qrcodegen.QrCode.Ecc.MEDIUM)
    n = qr.get_size()
    size = n + border * 2
    seg = []
    for y in range(n):
        for x in range(n):
            if qr.get_module(x, y):
                seg.append("M%d,%dh1v1h-1z" % (x + border, y + border))
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="200" height="200" '
            'shape-rendering="crispEdges"><rect width="100%%" height="100%%" fill="#fff"/>'
            '<path d="%s" fill="#111"/></svg>') % (size, size, "".join(seg))


# ------------------------------------------------------------------ disk list

def list_disks_win():
    # 只列 USB 闪存类（排除 USB 机械 / 大容量外置硬盘，免得误选被清空）
    ps = ("$pd = Get-PhysicalDisk | Where-Object { $_.BusType -eq 'USB' -and $_.MediaType -ne 'HDD' -and $_.Size -gt 0 -and $_.Size -lt 600GB }; "
          "$pd | ForEach-Object { $d = Get-Disk -Number $_.DeviceId; "
          "[pscustomobject]@{ Number=$d.Number; FriendlyName=$d.FriendlyName; Size=$d.Size; "
          "OperationalStatus=[string]$d.OperationalStatus } } | ConvertTo-Json -Compress")
    r = _run(["powershell", "-NoProfile", "-Command", ps], 40)
    txt = r.stdout.decode("gbk", "replace").strip()
    if not txt:
        return []
    try:
        d = json.loads(txt)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(d, dict):
        d = [d]
    return [{"id": str(x.get("Number")), "name": x.get("FriendlyName") or "USB Disk",
             "size_gb": round((x.get("Size") or 0) / 1e9, 1), "bus": "USB",
             "status": x.get("OperationalStatus") or ""} for x in d]


def list_disks_mac():
    r = _run(["diskutil", "list", "-plist", "external"], 30)
    out = []
    try:
        pl = plistlib.loads(r.stdout)
        for d in pl.get("AllDisksAndPartitions", []):
            dev = d.get("DeviceIdentifier", "")
            if not dev.startswith("disk"):
                continue
            info = plistlib.loads(_run(["diskutil", "info", "-plist", dev], 15).stdout or b"")
            if info.get("VirtualOrPhysical") == "Virtual" or info.get("BusProtocol") != "USB":
                continue  # 只要真 USB 盘，滤掉磁盘镜像 / 内置盘
            out.append({"id": dev, "name": info.get("MediaName") or info.get("VolumeName") or dev,
                        "size_gb": round((info.get("TotalSize") or d.get("Size") or 0) / 1e9, 1),
                        "bus": info.get("BusProtocol") or "USB", "status": "Online"})
    except Exception:  # noqa: BLE001
        pass
    return out


def list_disks_linux():
    r = _run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,MODEL,TRAN,RM"], 20)
    out = []
    try:
        d = json.loads(r.stdout.decode() or "{}")
        for x in d.get("blockdevices", []):
            if x.get("rm") in (True, "1", 1) or x.get("tran") == "usb":
                out.append({"id": "/dev/" + x["name"], "name": (x.get("model") or x["name"]).strip(),
                            "size_gb": round(int(x.get("size") or 0) / 1e9, 1), "bus": "USB", "status": ""})
    except Exception:  # noqa: BLE001
        pass
    return out


def list_disks():
    if IS_WIN:
        return list_disks_win()
    if IS_MAC:
        return list_disks_mac()
    return list_disks_linux()


# ------------------------------------------------------------------ raw write (mac/linux)

def _write_raw(path, data, cb=None):
    chunk = 4 * 1024 * 1024
    flags = os.O_WRONLY | getattr(os, "O_SYNC", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        try:
            os.lseek(fd, 0, 0)
        except OSError:
            pass
        off = 0
        while off < len(data):
            n = os.write(fd, data[off:off + chunk])
            if n <= 0:
                raise IOError("short write at %d" % off)
            off += n
            if cb:
                cb(off)
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)


def _verify_raw(path, expect_sha, length):
    h = hashlib.sha256()
    left = length
    chunk = 4 * 1024 * 1024
    with open(path, "rb") as f:
        while left > 0:
            b = f.read(min(chunk, left))
            if not b:
                break
            h.update(b)
            left -= len(b)
    return h.hexdigest() == expect_sha


# ------------------------------------------------------------------ raw write (Windows)

def _win_clear(disk_id, lg=None):
    """diskpart 清盘；把输出逐行记日志，返回是否成功（没有管理员权限时 diskpart 会报「拒绝访问」）。"""
    r = _run(["diskpart"], 45, inp=("select disk %s\r\nclean\r\n" % disk_id).encode())
    out = ((r.stdout or b"") + b"\n" + (r.stderr or b"")).decode("gbk", "replace")
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    for ln in lines:
        if lg:
            lg("diskpart: %s" % ln)
    time.sleep(2)
    bad = r.returncode != 0 or any(("遇到错误" in ln) or ("encountered an error" in ln) for ln in lines)
    return (not bad), lines


def _win_open(path, write=False):
    import ctypes
    import ctypes.wintypes as wt
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    CreateFileW = k.CreateFileW
    CreateFileW.restype = wt.HANDLE
    CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    access = 0xC0000000 if write else 0x80000000
    h = CreateFileW(path, access, 3, None, 3, 0x80, None)
    if h in (None, 0) or h == ctypes.c_void_p(-1).value or h == wt.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "CreateFileW(%s) failed" % path)
    return k, h, ctypes, wt


def _win_write(path, data, cb=None):
    k, h, ctypes, wt = _win_open(path, True)
    WriteFile = k.WriteFile
    WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    chunk = 4 * 1024 * 1024
    written = wt.DWORD(0)
    try:
        mv = (ctypes.c_char * len(data)).from_buffer_copy(data)
        base = ctypes.addressof(mv)
        off = 0
        while off < len(data):
            ln = min(chunk, len(data) - off)
            ok = WriteFile(h, ctypes.c_void_p(base + off), ln, ctypes.byref(written), None)
            if not ok:
                raise OSError(ctypes.get_last_error(), "WriteFile failed at %d" % off)
            off += written.value
            if cb:
                cb(off)
        k.FlushFileBuffers(h)
    finally:
        k.CloseHandle(h)


def _win_verify(path, expect_sha, length):
    k, h, ctypes, wt = _win_open(path, False)
    ReadFile = k.ReadFile
    ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    hh = hashlib.sha256()
    buf = ctypes.create_string_buffer(4 * 1024 * 1024)
    gotd = wt.DWORD(0)
    left = length
    try:
        while left > 0:
            ln = min(4 * 1024 * 1024, left)
            ok = ReadFile(h, buf, ln, ctypes.byref(gotd), None)
            if not ok or gotd.value == 0:
                break
            hh.update(buf.raw[:gotd.value])
            left -= gotd.value
    finally:
        k.CloseHandle(h)
    return hh.hexdigest() == expect_sha


# ------------------------------------------------------------------ write


def _osa_quote(script: str) -> str:
    return '"' + script.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _write_mac(disk, image, expect_sha, lg, pr):
    import tempfile
    # 镜像必须放 /tmp（/private/tmp）：TMPDIR 在 /var/folders/… 属 TCC 保护目录，子进程 root 读不了
    fd, img_path = tempfile.mkstemp(prefix="teduo_", suffix=".img", dir="/tmp")
    ask_path = "/tmp/tdu_askpass_%d.sh" % os.getpid()
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(image)
        os.chmod(img_path, 0o644)
        # sudo 的 askpass 小脚本：用系统弹窗问一次开机密码
        ask = (
            "#!/bin/sh\n"
            "/usr/bin/osascript -e 'display dialog \"一键签 需要管理员权限来写 U 盘。\" & return & "
            "\"请输入 Mac 开机密码：\" default answer \"\" with hidden answer buttons {\"取消\", \"好\"} "
            "default button \"好\" with icon caution' -e 'text returned of result' 2>/dev/null || exit 1\n"
        )
        with open(ask_path, "w") as f:
            f.write(ask)
        os.chmod(ask_path, 0o700)
        lg("写入 → /dev/r%s（弹窗里输一次开机密码）" % disk)
        pr(0.05, "等待授权…（请输入 Mac 开机密码）")
        inner = (
            "diskutil unmountDisk force /dev/%(d)s >/dev/null 2>&1; echo TDU:UMOUNT:$?; "
            "/bin/dd if=%(img)s of=/dev/r%(d)s bs=4m 2>/tmp/tdu_dd.err; echo TDU:DD:$?; "
            "head -c 300 /tmp/tdu_dd.err | tr '\\n' ' ' | sed 's/^/TDU:DDERR:/'; echo; "
            "sync; "
            "got=$(/bin/dd if=/dev/r%(d)s bs=4m count=32 2>/dev/null | /usr/bin/shasum -a 256 | /usr/bin/cut -d' ' -f1); "
            "echo TDU:VERIFY:$got; "
            "diskutil eject /dev/%(d)s >/dev/null 2>&1; echo TDU:EJECT:$?; true"
        ) % {"d": disk, "img": img_path}
        # 关键：不能用 osascript「with administrator privileges」——它经 securityd 起的 root 进程不继承
        # 本 app 的「完全磁盘访问权限」，dd 会 Operation not permitted。改用 sudo -A：sudo 是 一键签 的子进程，
        # 子进程继承 responsible app 的 FDA，dd 就能写 /dev/rdiskn。
        env = os.environ.copy()
        env["SUDO_ASKPASS"] = ask_path
        try:
            r = subprocess.run(["/usr/bin/sudo", "-A", "/bin/sh", "-c", inner],
                               capture_output=True, timeout=900, env=env, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return {"ok": False, "msg": "超时：等待授权/写入超过 15 分钟"}
        out = (r.stdout or b"").decode("utf-8", "replace")
        err = (r.stderr or b"").decode("utf-8", "replace")
        try:
            with open("/tmp/teduo_write.log", "a") as lf:
                lf.write("---- %s disk=%s rc=%s (sudo)\nOUT: %s\nERR: %s\n" % (time.strftime("%H:%M:%S"), disk, r.returncode, out[:800], err[:400]))
        except OSError:
            pass
        info = {}
        for ln in out.splitlines():
            if ln.startswith("TDU:"):
                k, _, v = ln[4:].partition(":")
                info[k] = v.strip()
                if k in ("UMOUNT", "DD", "DDERR", "EJECT"):
                    lg(ln)
        if "a terminal is required" in err or "no tty" in err or "no password was provided" in err or "incorrect password" in err:
            return {"ok": False, "msg": "已取消或密码不对：写盘需要开机密码授权"}
        if "Operation not permitted" in (info.get("DDERR", "") or err):
            return {"ok": False, "need_fda": True, "msg": "没有「完全磁盘访问权限」：去 系统设置 → 隐私与安全性 → 完全磁盘访问权限，打开「一键签」的开关，然后重开一键签再试。"}
        got = info.get("VERIFY", "")
        dd_rc = info.get("DD", "")
        if dd_rc not in ("0", ""):
            return {"ok": False, "msg": "写盘失败（dd rc=%s）：%s" % (dd_rc, (info.get("DDERR", "") or err.strip())[:160])}
        if not got:
            return {"ok": False, "msg": "写盘失败：%s" % (err.strip()[:160] or "未拿到校验结果")}
        if got != expect_sha:
            lg("回读 sha256=%s 期望=%s" % (got[:16], expect_sha[:16]))
            return {"ok": False, "msg": "写入完成但回读校验不一致（sha256 %s… ≠ %s…）" % (got[:12], expect_sha[:12])}
        lg("回读一致 = True")
        return {"ok": True, "msg": "完成，回读校验通过（sha256 %s…）" % expect_sha[:16]}
    finally:
        for f in (img_path, ask_path):
            try:
                os.unlink(f)
            except OSError:
                pass


def write_disk(disk: str, image: bytes, expect_sha: str, on_log=None, on_progress=None):
    """把镜像写到 disk，并回读校验。返回 {ok, msg, seconds}。"""
    t0 = time.time()

    def lg(s):
        if on_log:
            on_log(str(s))

    def pr(p, msg):
        if on_progress:
            on_progress(max(0.0, min(1.0, p)), msg)

    size = len(image)
    try:
        if IS_WIN:
            if not has_admin():
                lg("当前进程不是管理员权限，无法写物理磁盘")
                return {"ok": False, "need_admin": True, "seconds": round(time.time() - t0, 1), "msg": NEED_ADMIN_MSG}
            pr(0.02, "清空 U 盘分区…")
            lg("diskpart clean PhysicalDrive%s" % disk)
            cleaned, _lines = _win_clear(disk, lg)
            if not cleaned:
                lg("diskpart 清空失败，继续尝试直接写入")
            path = r"\\.\PhysicalDrive%s" % disk
            lg("写入 → %s" % path)
            _win_write(path, image, lambda off: pr(0.05 + 0.8 * off / size, "写入中 %.0f%%" % (100.0 * off / size)))
            pr(0.88, "回读校验…")
            ok = _win_verify(path, expect_sha, size)
        elif IS_MAC:
            # 一键签本体是普通用户权限：macOS 写 /dev/rdiskN 必须 root → 用 osascript 弹一次管理员密码授权，
            # 在一个提权 shell 里完成 unmount → dd → 回读 sha256 校验 → eject。
            r = _write_mac(disk, image, expect_sha, lg, pr)
            ok = r.get("ok")
            pr(1.0, r.get("msg", ""))
            return {"ok": bool(ok), "seconds": round(time.time() - t0, 1), "msg": r.get("msg", "")}
        else:
            path = disk
            _write_raw(path, image, lambda off: pr(0.05 + 0.8 * off / size, "写入中 %.0f%%" % (100.0 * off / size)))
            pr(0.88, "回读校验…")
            ok = _verify_raw(path, expect_sha, size)
        lg("回读一致 = %s" % ok)
        pr(1.0, "完成" if ok else "校验不一致")
        return {"ok": bool(ok), "seconds": round(time.time() - t0, 1),
                "msg": ("完成，回读校验通过（sha256 %s…）" % expect_sha[:16]) if ok else "写入完成但回读校验不一致！"}
    except Exception as e:  # noqa: BLE001
        lg("错误：%r" % e)
        if IS_WIN and isinstance(e, OSError) and (e.errno == 5 or getattr(e, "winerror", None) == 5):
            if not has_admin():
                return {"ok": False, "need_admin": True, "seconds": round(time.time() - t0, 1), "msg": NEED_ADMIN_MSG}
            return {"ok": False, "seconds": round(time.time() - t0, 1),
                    "msg": "系统拒绝访问 U 盘（错误 5）：可能有其他程序正在占用它，关掉资源管理器窗口、退出杀毒软件后重试"}
        return {"ok": False, "seconds": round(time.time() - t0, 1), "msg": "失败：%s" % e}
