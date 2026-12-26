"""Day-level health alert for DuMate Daily.

GitHub Actions free-tier ``schedule`` is frequently delayed or dropped, so using
its runs as a short-period Healthchecks heartbeat produces repeated DOWN/UP
false alarms. This module instead checks the *business outcome* recorded in
``last-run.json`` and sends at most one Feishu alert per Beijing calendar day,
only when today's claim genuinely did not succeed.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import requests

BJ = timezone(timedelta(hours=8))
SUCCESS_RESULTS = frozenset({"CLAIMED", "ALREADY_CLAIMED"})
# Give the early scheduled slots time to run before alerting on a "no run today".
DEFAULT_HOUR_THRESHOLD = 12


def now_bj(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(BJ)


def today_bj(now: Optional[datetime] = None) -> str:
    return now_bj(now).strftime("%Y-%m-%d")


def load_json(path: Path | str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_success_today(rec: Mapping[str, Any], today: str) -> bool:
    """True only when today's run reported a verified successful claim."""
    if not str(rec.get("last_run_bj") or "").startswith(today):
        return False
    if not rec.get("success") or rec.get("failed") or rec.get("lottery_failed"):
        return False
    return rec.get("result") in SUCCESS_RESULTS


def decide_alert(
    rec: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
    hour_threshold: int = DEFAULT_HOUR_THRESHOLD,
) -> tuple[bool, str, dict[str, Any]]:
    """Return (should_alert, reason, next_state) with at most one alert per day."""
    bj_now = now_bj(now)
    today = bj_now.strftime("%Y-%m-%d")
    next_state = dict(state)

    if state.get("alert_date") == today:
        return False, "already alerted today", next_state

    if is_success_today(rec, today):
        next_state["last_ok_date"] = today
        return False, "claimed today", next_state

    ran_today = str(rec.get("last_run_bj") or "").startswith(today)
    explicit_failure = ran_today and bool(
        rec.get("failed")
        or rec.get("lottery_failed")
        or rec.get("success") is False
        or rec.get("result") == "NO_REPORT"
    )
    if not explicit_failure and bj_now.hour < hour_threshold:
        return False, "waiting for scheduled runs", next_state

    reason = "last run failed" if explicit_failure else "no successful run today"
    next_state["alert_date"] = today
    next_state["reason"] = reason
    return True, reason, next_state


def send_feishu(webhook: str, title: str, text: str, *, timeout: float = 10.0) -> bool:
    """Send a Feishu post message; verify both HTTP and business status codes."""
    if not webhook:
        return False
    payload = {
        "msg_type": "post",
        "content": {
            "post": {
                "zh_cn": {
                    "title": title,
                    "content": [
                        [{"tag": "text", "text": line}]
                        for line in text.splitlines()
                        if line.strip()
                    ],
                }
            }
        },
    }
    try:
        resp = requests.post(webhook, json=payload, timeout=timeout)
    except requests.RequestException:
        return False
    if not 200 <= resp.status_code < 300:
        return False
    try:
        body = resp.json()
    except ValueError:
        return True
    if not isinstance(body, dict):
        return True
    code = body.get("code", body.get("StatusCode", 0))
    return str(code) in ("0", "200", "1000")


def main(argv: Optional[list[str]] = None) -> int:
    del argv
    rec = load_json("last-run.json")
    state = load_json(".guard-state.json")
    alert, reason, next_state = decide_alert(rec, state)

    if alert:
        title = "DuMate 每日领取异常"
        text = (
            "北京时间 %s：%s。\n"
            "请检查仓库 Actions 运行记录与 Cookie 是否过期。"
            % (today_bj(), reason)
        )
        if not send_feishu(os.environ.get("FEISHU_WEBHOOK", "").strip(), title, text):
            print("feishu alert send failed", file=sys.stderr, flush=True)
            return 1
        next_state["alert_sent_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        print("feishu alert sent: " + reason, flush=True)

    Path(".guard-state.json").write_text(
        json.dumps(next_state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {"alert": alert, "reason": reason, "state": next_state},
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
