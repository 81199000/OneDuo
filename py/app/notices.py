"""统一通知：跟抖多 / 果多 / 音多共用 dl.oneduo.app/oneduo/notices.json（发布用 oneduo-release/notice.py）。

规则同 App：新通知（popup 不为 false、没弹过、没读过）打开一键签时弹一次；「通知」页看历史，未读有红点。
已读 / 已弹记在数据目录的 notices.json，拉到的列表也缓存一份（没网时还能看历史）。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from . import core

log = logging.getLogger(__name__)
URL = "https://dl.oneduo.app/oneduo/notices.json"
APP = "oneduo"
_OPS = ("<=", ">=", "<", ">", "=")


def _store() -> Path:
    return core.data_dir() / "notices.json"


def _state() -> dict:
    try:
        d = json.loads(_store().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    try:
        p = _store()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), "utf-8")
        tmp.replace(p)
    except OSError:
        log.exception("notices save")


def _ver(s: str) -> tuple[int, ...]:
    return tuple(int(x) if x.isdigit() else 0 for x in re.sub(r"^[vV]", "", s.strip()).split("."))


def _cmp(a: str, b: str) -> int:
    x, y = _ver(a), _ver(b)
    n = max(len(x), len(y))
    x, y = x + (0,) * (n - len(x)), y + (0,) * (n - len(y))
    return (x > y) - (x < y)


def matches(rule: str | None, version: str) -> bool:
    """版本条件："<0.3.4" / "<=…" / ">=…" / ">…" / "=…"，多个用空格隔开（同时满足）"""
    for part in (rule or "").split():
        op = next((o for o in _OPS if part.startswith(o)), None)
        if not op:
            continue
        c = _cmp(version, part[len(op):])
        ok = {"<=": c <= 0, ">=": c >= 0, "<": c < 0, ">": c > 0, "=": c == 0}[op]
        if not ok:
            return False
    return True


def applies(n: dict, app: str = APP, version: str = core.VERSION) -> bool:
    apps = n.get("apps") or []
    if apps and app not in apps:
        return False
    return matches((n.get("versions") or {}).get(app), version)


def parse(raw: bytes) -> list[dict]:
    try:
        items = json.loads(raw).get("notices", [])
    except (ValueError, AttributeError):
        return []
    return [n for n in items if isinstance(n, dict) and n.get("id") and n.get("title")]


def refresh() -> list[dict] | None:
    """拉一次；失败返回 None（界面接着用缓存）"""
    try:
        raw = core.http_get(URL, timeout=10, accept="application/json")
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:   # 还没发过任何通知
            raw = b'{"notices":[]}'
        else:
            log.info("notices fetch failed: %s", e)
            return None
    mine = [n for n in parse(raw) if applies(n)]
    st = _state()
    st["cache"] = mine
    _save(st)
    return mine


def snapshot(fetch: bool = True, want_popup: bool = True) -> dict:
    """给界面：列表（带 read）、未读数、该弹的那条（取到后就记为已弹）"""
    items = refresh() if fetch else None
    st = _state()
    if items is None:
        items = st.get("cache", [])
    read, shown = set(st.get("read", [])), set(st.get("shown", []))
    out = [dict(n, read=n["id"] in read) for n in items]
    pop = want_popup and next((n for n in out if n.get("popup") is not False and not n["read"] and n["id"] not in shown), None)
    if pop:
        st["shown"] = (st.get("shown", []) + [pop["id"]])[-300:]
        _save(st)
    return {"items": out, "unread": sum(not n["read"] for n in out), "popup": pop or None}


def mark_read(ids: list[str] | None = None) -> dict:
    """ids 为空 = 全部已读"""
    st = _state()
    if ids is None:
        ids = [n["id"] for n in st.get("cache", [])]
    st["read"] = list(dict.fromkeys(st.get("read", []) + list(ids)))[-300:]
    _save(st)
    return snapshot(fetch=False, want_popup=False)
