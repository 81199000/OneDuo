"""一键签 · 多 Apple ID 账号

plumesign 本身能存多个 Apple ID（令牌在 plume_dir()/accounts.json，选了哪个是 selected_account），
这里在它上面加一层：
  - 每个账号用了几个 App 名额（免费 Apple ID 同时最多 3 个）
  - 自动分配：签 App 时挑一个还有名额的账号，原来用哪个签的继续用哪个（续签 / 更新不换账号）
  - 手动：只用当前选中的账号

账号名额怎么算：installs.json 里 sign_mode=apple_id、还没过期、用这个账号签的记录条数。
旧记录没有 account 字段的，算在当时选中（第一个）的账号头上。
"""
from __future__ import annotations

import json
import logging
import subprocess
import time
from typing import Optional

from . import certs, core

log = logging.getLogger("onetap.accounts")
LIMIT = 3                       # 免费 Apple ID 同时最多装 3 个 App


def _usage_file():
    return core.data_dir() / "installs.json"


def _records() -> dict:
    try:
        return json.loads(_usage_file().read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def saved() -> list[str]:
    """已保存的账号，当前选中的排第一（跟 core.saved_accounts 一样，读同一份文件）"""
    return core.saved_accounts()


def usage() -> dict[str, int]:
    """{账号: 已用名额}，只数还在有效期内的 Apple ID 签名记录"""
    accts = saved()
    if not accts:
        return {}
    counts = {a: 0 for a in accts}
    now = time.time()
    for r in _records().values():
        if r.get("sign_mode", certs.APPLE_ID) != certs.APPLE_ID:
            continue
        if r.get("expires_at", 0) <= now:
            continue
        who = r.get("account") or accts[0]     # 旧记录没记账号 → 算当前账号
        if who in counts:
            counts[who] += 1
    return counts


def auto_mode() -> bool:
    return bool(core.get_pref("account_auto", True))


def set_auto(on: bool) -> None:
    core.set_pref("account_auto", bool(on))


def info() -> dict:
    accts = saved()
    cnt = usage()
    return {"accounts": [{"email": a, "used": cnt.get(a, 0), "limit": LIMIT} for a in accts],
            "current": accts[0] if accts else "", "auto": auto_mode()}


def choose(for_account: Optional[str] = None) -> str:
    """接下来用哪个账号签。
    for_account：这个 App 上次是谁签的（有就继续用它，续签不换账号）。
    没有可选账号 / 名额全满时返回空字符串，由调用方报错。"""
    accts = saved()
    if not accts:
        return ""
    if for_account and for_account in accts:
        return for_account
    if not auto_mode():
        return accts[0]
    cnt = usage()
    free = [a for a in accts if cnt.get(a, 0) < LIMIT]
    if not free:
        return ""
    # 名额用得最少的优先；一样多时保持 plumesign 的顺序（当前选中的在前）
    return min(free, key=lambda a: cnt.get(a, 0))


def switch(email: str) -> None:
    """把 plumesign 当前账号切到 email（之后签名 / 查登录状态都用它）"""
    email = core.normalize_apple_id(email)
    if not email:
        raise core.SignError("账号是空的")
    if saved() and saved()[0] == email:
        return
    exe = core.plumesign_path()
    if not exe:
        raise core.SignError("找不到 plumesign 签名组件")
    try:
        r = subprocess.run([str(exe), "account", "switch", email], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30, stdin=subprocess.DEVNULL, env=core.plume_env(),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:  # noqa: BLE001
        raise core.SignError("切换账号失败：" + str(e))
    if r.returncode != 0:
        err = core._error_part((r.stdout or "") + "\n" + (r.stderr or ""))
        raise core.SignError(core.friendly(err) if err else "切换账号失败")
    log.info("switched account to %s", email)


def logout_account(email: str) -> None:
    """退出指定账号：先切到它再 logout（plumesign 的 logout 只退当前账号）"""
    email = core.normalize_apple_id(email)
    if not email:
        return
    try:
        switch(email)
    except core.SignError:
        pass
    core.logout()

