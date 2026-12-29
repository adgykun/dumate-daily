#!/usr/bin/env python3
"""DuMate 签到门禁多组合探针（只读优先，成功即停，不打印凭据）。

背景：2026-12-29 服务端返回 code=410105「您当前版本无法参加此活动，请更新成最新版本」。
社区 2026-12-22 真机定案要求整套桌面六件套，尤其 User-Agent 必须是
qianfan-desktop-app/<version> 而非旧 DuMate/<version>，且 Referer 为 <base>/app。
本探针按「域 × 客户端形状 × 版本」逐一试 GET loginBonusInfo，仅当 GET 通过且
hasIssued=false 时才 POST loginBonus；一旦某个组合成功立刻停止，避免重复领取。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dumate_daily as dd  # noqa: E402

BASES = [
    "https://console.bce.baidu.com",
    "https://dumate.baidu.com",
    "https://www.dumate.cn",
]

SHAPES = [
    ("official_100", "1.0.100", "qianfan-desktop-app"),
    ("official_105", "1.0.105", "qianfan-desktop-app"),
    ("official_107", "1.0.107", "qianfan-desktop-app"),
    ("legacy_dumate_105", "1.0.105", "DuMate"),
]

UA_TEMPLATE = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "{app}/{version} Chrome/150.0.7871.114 Electron/43.1.1 Safari/537.36"
)


def make_headers(base: str, app: str, version: str, cookie: str, csrf: str, device_id: str, post: bool) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "User-Agent": UA_TEMPLATE.format(app=app, version=version),
        "Origin": base,
        "Referer": base + "/app",
        "Cookie": cookie,
        "dumate-version": version,
        "X-Dumate-Client-Type": "desktop",
        "X-Dumate-Device-Id": device_id,
        "X-Dumate-Channel": dd.DUMATE_CHANNEL,
    }
    if csrf:
        headers["csrftoken"] = csrf
    if post:
        headers["Content-Type"] = "application/json"
        headers["X-Requested-With"] = "XMLHttpRequest"
    return headers


def brief(payload: dict) -> dict:
    result = payload.get("result")
    info = result if isinstance(result, dict) else {}
    return {
        "code": payload.get("code"),
        "success": payload.get("success"),
        "msg": str(payload.get("message") or payload.get("msg") or "")[:120],
        "hasIssued": info.get("hasIssued"),
        "totalPoints": info.get("totalPoints"),
        "totalTimes": info.get("totalTimes"),
        "signInDays": info.get("signInDays"),
    }


def main() -> int:
    accounts = dd.load_accounts()
    acc = accounts[0]
    cookie = str(acc["cookie_header"])
    csrf = str(acc.get("csrf") or "")
    device_id = dd._device_id(acc)
    print("probe_accounts=%d device_prefix=%s" % (len(accounts), device_id[:18]), flush=True)

    combos = []
    for base in BASES:
        for name, version, app in SHAPES:
            combos.append((base, name, version, app))
    # 优先 console，再 Web 域；优先社区真机定案形状
    combos.sort(key=lambda item: (0 if "console" in item[0] else 1, SHAPES.index(next(s for s in SHAPES if s[0] == item[1]))))

    session = requests.Session()
    for base, shape, version, app in combos:
        label = "%s | %s | %s" % (base, shape, version)
        try:
            get_resp = session.get(
                base + dd.LOGIN_BONUS_INFO_PATH,
                headers=make_headers(base, app, version, cookie, csrf, device_id, False),
                timeout=dd.REQUEST_TIMEOUT,
                allow_redirects=False,
            )
            payload = get_resp.json()
        except Exception as exc:
            print(json.dumps({"combo": label, "phase": "GET", "error": str(exc)[:120]}, ensure_ascii=False), flush=True)
            continue
        info = brief(payload)
        print(json.dumps({"combo": label, "phase": "GET", **info}, ensure_ascii=False), flush=True)

        if str(info["code"]) not in ("0", "None") or payload.get("success") is False:
            continue
        if info["hasIssued"]:
            print(json.dumps({"combo": label, "phase": "DONE", "reason": "already_issued"}, ensure_ascii=False), flush=True)
            return 0

        try:
            post_resp = session.post(
                base + dd.LOGIN_BONUS_CLAIM_PATH,
                headers=make_headers(base, app, version, cookie, csrf, device_id, True),
                json={},
                timeout=dd.REQUEST_TIMEOUT,
                allow_redirects=False,
            )
            post_payload = post_resp.json()
        except Exception as exc:
            print(json.dumps({"combo": label, "phase": "POST", "error": str(exc)[:120]}, ensure_ascii=False), flush=True)
            continue
        post_info = brief(post_payload)
        print(json.dumps({"combo": label, "phase": "POST", **post_info}, ensure_ascii=False), flush=True)
        ok = payload.get("success") is not False and str(post_payload.get("code")) in ("0", "None")
        if ok:
            print(json.dumps({"PROBE_SUCCESS": True, "combo": label}, ensure_ascii=False), flush=True)
            return 0

    print(json.dumps({"PROBE_SUCCESS": False}, ensure_ascii=False), flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
