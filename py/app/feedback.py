"""一键签 · 问题反馈（和 GuoDuo / DouDuo App 里的「问题反馈」同一套后端：oneduo.app/api/feedback）

- 系统版本、电脑型号、一键签版本自动填好（用户可改）；不碰 Apple ID、证书、设备 UDID。
- 附件：截图最多 3 张，视频 1 段；视频超过 10MB 时 Mac 用系统自带 avconvert 压到 720p（Windows 没有系统转码工具，原样上传，超过 40MB 拦下）。
- 日志：OneTapInstall.log 最后 1MB；上传前把 Apple ID 邮箱、手机 UDID、设备名换成代号。
- 提交后编号 + 查询 token 存在本机 feedback.json，「我的反馈」凭它们到 /api/feedback-status 查进度，「暂时没能复现」时可补充。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import core

log = logging.getLogger("onetap.feedback")
BASE = "https://oneduo.app"
COMPRESS_OVER = 10 * 1024 * 1024
MAX_VIDEO = 40 * 1024 * 1024
MAX_IMG = 4 * 1024 * 1024
IMG_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".heic": "image/heic"}
VIDEO_EXT = {".mp4": "video/mp4", ".mov": "video/quicktime", ".m4v": "video/x-m4v"}
STATUS_LABEL = {"received": "已收到", "working": "处理中", "cannot_reproduce": "暂时没能复现", "fixed": "已修复", "closed": "已关闭"}


def _store() -> Path:
    return core.data_dir() / "feedback.json"


def records() -> list[dict]:
    try:
        return json.loads(_store().read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return []


def _save(recs: list[dict]):
    _store().write_text(json.dumps(recs, ensure_ascii=False, indent=1), "utf-8")


def defaults(log_path: Path) -> dict:
    """反馈页打开时自动填好的内容"""
    model = ""
    if sys.platform == "darwin":
        try:
            model = subprocess.run(["sysctl", "-n", "hw.model"], capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:  # noqa: BLE001
            pass
        chip = platform.machine()
        model = f"Mac（{'Apple 芯片' if chip == 'arm64' else 'Intel'}）{model}".strip()
    elif sys.platform == "win32":
        model = f"Windows 电脑（{platform.machine()}）"
    size = log_path.stat().st_size if log_path.exists() else 0
    return {"device": model, "system": core.system_label(), "version": f"一键签 {core.VERSION}", "log_bytes": min(size, 1 << 20)}


# MARK: 日志脱敏

def scrub(text: str) -> str:
    """Apple ID 邮箱、手机 UDID、设备名 → 代号（同一个值同一个代号，方便对照前后）"""
    names: dict[str, str] = {}

    def code(prefix, v):
        return names.setdefault(v, f"<{prefix}{sum(1 for k in names.values() if k.startswith('<' + prefix)) + 1}>")

    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", lambda m: code("AppleID", m.group(0)), text)
    text = re.sub(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}\b|\b[0-9a-f]{40}\b", lambda m: code("设备", m.group(0)), text)
    # devices: [('無為', 'WiFi')] / → 無為-Duo / to 無為
    text = re.sub(r"\('([^']+)', '(WiFi|USB|Network|Wired)'\)", lambda m: f"('{code('手机', m.group(1))}', '{m.group(2)}')", text)
    text = re.sub(r"(→ |to )([^\s(:]+)( \(|:|$)", lambda m: m.group(1) + code("手机", m.group(2)) + m.group(3), text, flags=re.M)
    return text


def log_tail(log_path: Path) -> bytes | None:
    if not log_path.exists():
        return None
    data = log_path.read_bytes()[-(1 << 20):]
    nl = data.find(b"\n")
    if 0 <= nl < len(data) - 1:
        data = data[nl + 1:]
    return scrub(data.decode("utf-8", "replace")).encode("utf-8")


# MARK: 附件

def compress_video(src: Path) -> Path:
    """>10MB 的视频：Mac 用系统自带 avconvert 压到 720p（不带位置等元数据）；其他平台原样返回"""
    if src.stat().st_size <= COMPRESS_OVER or sys.platform != "darwin" or not shutil.which("avconvert"):
        return src
    out = Path(tempfile.gettempdir()) / f"onetap-fb-{uuid.uuid4().hex[:8]}.mp4"
    r = subprocess.run(["avconvert", "--source", str(src), "--preset", "Preset1280x720", "--output", str(out),
                        "--replace", "--disableMetadataFilter"], capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not out.exists():
        log.warning("feedback compress failed: %s", (r.stderr or r.stdout)[-300:])
        return src
    if out.stat().st_size > COMPRESS_OVER * 2:   # 720p 还太大（长视频）：再压一档
        out2 = out.with_name(out.stem + "-s.mp4")
        r = subprocess.run(["avconvert", "--source", str(out), "--preset", "PresetMediumQuality", "--output", str(out2), "--replace"],
                           capture_output=True, text=True, timeout=600)
        if r.returncode == 0 and out2.exists() and out2.stat().st_size < out.stat().st_size:
            out.unlink(missing_ok=True)
            out = out2
    return out if out.stat().st_size < src.stat().st_size else src


def describe(path: str) -> dict:
    p = Path(path)
    ext = p.suffix.lower()
    kind = "image" if ext in IMG_EXT else "video" if ext in VIDEO_EXT else ""
    return {"path": str(p), "name": p.name, "size": p.stat().st_size if p.exists() else 0, "kind": kind}


# MARK: 网络

class _Form:
    def __init__(self):
        self.boundary = "onetap-" + uuid.uuid4().hex
        self.parts: list[bytes] = []

    def field(self, name, value):
        self.parts.append(f'--{self.boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())

    def file(self, name, filename, ctype, data: bytes):
        self.parts.append(f'--{self.boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                          f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n")

    def body(self) -> bytes:
        return b"".join(self.parts) + f"--{self.boundary}--\r\n".encode()


def _post(path: str, form: _Form) -> dict:
    req = urllib.request.Request(BASE + path, data=form.body(), method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={form.boundary}", "User-Agent": core.UA})
    try:
        with urllib.request.urlopen(req, timeout=300, context=core.ssl_context()) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": f"提交失败（HTTP {e.code}），稍后再试"}


def _attach(form: _Form, images: list[str], video: str, log_bytes: bytes | None, on_step=None) -> tuple[int, int]:
    n_img = 0
    for p in images[:3]:
        p = Path(p)
        ctype = IMG_EXT.get(p.suffix.lower())
        if not ctype or not p.exists() or p.stat().st_size > MAX_IMG:
            continue
        form.file("images", p.name, ctype, p.read_bytes())
        n_img += 1
    vbytes = 0
    if video:
        src = Path(video)
        if on_step:
            on_step("视频压缩中…" if src.stat().st_size > COMPRESS_OVER else "准备上传…")
        v = compress_video(src)
        vbytes = v.stat().st_size
        if vbytes > MAX_VIDEO:
            raise core.SignError(f"视频压完还有 {vbytes // 1048576}MB，超过 40MB 传不上去，剪短一点再选")
        form.file("video", "video" + (v.suffix.lower() or ".mp4"), VIDEO_EXT.get(v.suffix.lower(), "video/mp4"), v.read_bytes())
        if v != src:
            v.unlink(missing_ok=True)
    if log_bytes:
        form.file("log", "log.txt", "text/plain", log_bytes)
    return n_img, vbytes


def submit(kind: str, text: str, device: str, system: str, images: list[str], video: str, attach_log: bool,
           log_path: Path, opened_ms: int, on_step=None) -> dict:
    form = _Form()
    for k, v in (("source", "app"), ("project", "一键签"), ("kind", kind), ("text", text.strip()[:2000]),
                 ("device", device[:80]), ("system", system[:40]), ("version", f"一键签 {core.VERSION}"), ("t", str(opened_ms))):
        form.field(k, v)
    logb = log_tail(log_path) if attach_log else None
    n_img, vbytes = _attach(form, images, video, logb, on_step)
    if on_step:
        on_step("上传中…")
    r = _post("/api/feedback", form)
    if not r.get("ok") or not r.get("id"):
        raise core.SignError(r.get("error") or "提交失败，稍后再试")
    rec = {"id": r["id"], "token": r.get("token"), "date": time.time(), "kind": kind, "text": text.strip(),
           "device": device, "system": system, "version": f"一键签 {core.VERSION}", "images": n_img,
           "video_bytes": vbytes or None, "log": bool(logb), "status": "received", "reply": "", "fixed_in": "",
           "unread": False, "supplements": 0}
    recs = records()
    recs.insert(0, rec)
    _save(recs)
    log.info("feedback submitted %s img=%d video=%d log=%d", rec["id"], n_img, vbytes, bool(logb))
    return rec


def supplement(fid: str, text: str, images: list[str], video: str, attach_log: bool, log_path: Path, on_step=None) -> dict:
    recs = records()
    rec = next((x for x in recs if x["id"] == fid), None)
    if not rec or not rec.get("token"):
        raise core.SignError("找不到这条反馈")
    form = _Form()
    d = defaults(log_path)
    for k, v in (("id", fid), ("token", rec["token"]), ("text", text.strip()[:2000]),
                 ("device", d["device"]), ("system", d["system"]), ("version", d["version"])):
        form.field(k, v)
    logb = log_tail(log_path) if attach_log else None
    _attach(form, images, video, logb, on_step)
    if on_step:
        on_step("上传中…")
    r = _post("/api/feedback-more", form)
    if not r.get("ok"):
        raise core.SignError(r.get("error") or "提交失败，稍后再试")
    rec["status"] = "working"
    rec["supplements"] = rec.get("supplements", 0) + 1
    _save(recs)
    return rec


def refresh() -> list[dict]:
    """拉处理进度。返回全部记录（状态有变的标 unread）"""
    recs = records()
    open_ = [x for x in recs if x.get("token") and x.get("status") != "closed"]
    if not open_:
        return recs
    q = ",".join(f"{x['id']}:{x['token']}" for x in open_[:30])
    req = urllib.request.Request(f"{BASE}/api/feedback-status?q={q}", headers={"User-Agent": core.UA})
    with urllib.request.urlopen(req, timeout=20, context=core.ssl_context()) as r:
        items = json.loads(r.read()).get("items") or []
    changed = False
    for s in items:
        rec = next((x for x in recs if x["id"] == s["id"]), None)
        if not rec:
            continue
        if (s.get("stage") or "") and (rec.get("stage") != s.get("stage") or rec.get("ticket") != s.get("ticket")):
            rec.update(stage=s["stage"], stage_at=s.get("stage_at") or "", ticket=s.get("ticket") or "", unread=True)
            changed = True
        if rec.get("status") != s["status"] or (rec.get("reply") or "") != (s.get("reply") or ""):
            rec.update(status=s["status"], reply=s.get("reply") or "", fixed_in=s.get("version") or "", unread=True)
            changed = True
    if changed:
        _save(recs)
    return recs


def mark_read(fid: str):
    recs = records()
    for x in recs:
        if x["id"] == fid:
            x["unread"] = False
    _save(recs)


# 工单进度（开发者那边的工单状态，自动同步）
STAGES = ["review", "investigating", "merge_pending", "merged", "released"]
STAGE_LABEL = {"review": "待审查", "investigating": "调查中", "merge_pending": "待合并", "merged": "已合并",
               "released": "已发布", "no_fix": "暂未定位", "closed": "已关闭"}
STAGE_HINT = {"review": "开发者还没开始看，排队中", "investigating": "开发者正在查原因、改代码",
              "merge_pending": "已经改好，等开发者审核代码", "merged": "修复已进主线，会带在下一个版本里",
              "released": "带着修复的新版本已发布，更新后就好", "no_fix": "暂时没找到原因，补充录屏能帮大忙",
              "closed": "这条反馈已经关闭"}


def public(recs: list[dict]) -> list[dict]:
    """给界面：不带 token"""
    return [{k: v for k, v in x.items() if k != "token"} | {"status_label": STATUS_LABEL.get(str(x.get("status")), "已收到"),
                                                           "can_supplement": bool(x.get("token")) and x.get("status") != "closed" and x.get("status") != "fixed",
                                                           "stage_label": STAGE_LABEL.get(str(x.get("stage")), ""),
                                                           "stage_hint": STAGE_HINT.get(str(x.get("stage")), ""),
                                                           "stage_index": STAGES.index(x["stage"]) if x.get("stage") in STAGES else -1}
            for x in recs]
