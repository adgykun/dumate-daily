#!/usr/bin/env python3
"""DuMate 签到门禁多组合探针（只读优先，成功即停，不打印凭据）。

与 dumate_daily.py 共用 PROFILE_CANDIDATES 与 headers_for_profile：
日常签到遇到 410105 会自动调用 autodetect_profile() 自愈；本脚本供手动排查、
查看各组合的具体响应，并同样把命中组合写回 .dumate-profile.json。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dumate_daily as dd  # noqa: E402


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
    print("probe_accounts=%d device_prefix=%s" % (len(accounts), dd._device_id(acc)[:18]), flush=True)

    session = requests.Session()
    for base, app, version in dd.PROFILE_CANDIDATES:
        profile = {"base_url": base, "app": app, "version": version, "referer_path": "/app"}
        label = "%s | %s | %s" % (base, app, version)
        try:
            get_resp = session.get(
                base + dd.LOGIN_BONUS_INFO_PATH,
                headers=dd.headers_for_profile(profile, acc, base_url=base, post=False),
                timeout=dd.REQUEST_TIMEOUT,
                allow_redirects=False,
            )
            payload = get_resp.json()
        except Exception as exc:
            print(json.dumps({"combo": label, "phase": "GET", "error": str(exc)[:120]}, ensure_ascii=False), flush=True)
            continue
        info = brief(payload)
        print(json.dumps({"combo": label, "phase": "GET", **info}, ensure_ascii=False), flush=True)
        if payload.get("success") is False or str(info["code"]) not in ("0", "None"):
            continue
        if info["hasIssued"]:
            dd._apply_profile(profile)
            dd._save_profile(profile)
            print(json.dumps({"combo": label, "phase": "DONE", "reason": "already_issued"}, ensure_ascii=False), flush=True)
            return 0

        try:
            post_resp = session.post(
                base + dd.LOGIN_BONUS_CLAIM_PATH,
                headers=dd.headers_for_profile(profile, acc, base_url=base, post=True),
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
        if post_payload.get("success") is not False and str(post_payload.get("code")) in ("0", "None"):
            dd._apply_profile(profile)
            dd._save_profile(profile)
            print(json.dumps({"PROBE_SUCCESS": True, "combo": label}, ensure_ascii=False), flush=True)
            return 0

    print(json.dumps({"PROBE_SUCCESS": False}, ensure_ascii=False), flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
