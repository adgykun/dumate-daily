#!/usr/bin/env python3
"""Baidu DuMate daily login bonus runner.

Credentials:
    DUMATE_COOKIES
        One account per line. Each line may be prefixed with "label|".
        The cookie value must come from a console.bce.baidu.com request and
        include bce-sessionid. bce-user-info is required when claiming.
    DUMATE_COOKIE
        Single-account fallback when DUMATE_COOKIES is empty.

The script reads the pre-claim state, submits the login bonus only when it is
available, then verifies both hasIssued and the positive totalPoints delta.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote_plus

import requests


PROVIDER = "dumate"
DEFAULT_BASE_URL = "https://console.bce.baidu.com"
BASE_URL_ENV = "DUMATE_BASE_URL"
COOKIES_ENV = "DUMATE_COOKIES"
COOKIE_ENV = "DUMATE_COOKIE"
COOKIE_FILE_ENV = "DUMATE_COOKIE_FILE"
NOTIFY_ENV = "DUMATE_NOTIFY"
NOTIFY_POLICY_ENV = "DUMATE_NOTIFY_POLICY"

LOGIN_BONUS_INFO_PATH = "/api/dumate/points/loginBonusInfo"
LOGIN_BONUS_CLAIM_PATH = "/api/dumate/points/loginBonus"
QUOTA_OVERVIEW_PATH = (
    "/api/dumate/points/quota_overview"
    "?timezone=Asia%2FShanghai&clientType=desktop&ignoreLoginBonus=true"
)
USER_INFO_PATH = "/api/dumate/user/info"

# 「搭子成长计划 / 好运充能站」抽奖
LOTTERY_STATUS_PATH = "/api/dumate/activity/growth-plan/draw/status"
LOTTERY_DRAW_PATH = "/api/dumate/activity/growth-plan/draw"
LOTTERY_CLAIM_PATH = "/api/dumate/activity/growth-plan/prize/claim"
LOTTERY_ENV = "DUMATE_LOTTERY"
LOTTERY_CONTACT_ENV = "DUMATE_CONTACT"
LOTTERY_MAX_DRAWS = 50

REQUEST_TIMEOUT = 20

# 2026-12-30 实测定案：签到写接口按「整套桌面客户端形状」判定，返回
# code=410105「您当前版本无法参加此活动，请更新成最新版本」并不只是版本号问题。
# 全套通过的组合（scripts/probe_checkin.py 实测 GET code=0 → POST code=0）：
#   User-Agent: ... qianfan-desktop-app/1.0.100 Chrome/150.0.7871.114 Electron/43.1.1 ...
#   dumate-version: 1.0.100, X-Dumate-Client-Type: desktop, X-Requested-With: XMLHttpRequest,
#   csrftoken, X-Dumate-Device-Id, Referer: <base>/app
# 旧 DuMate/<version> UA + 抬版本号（1.0.105~1.0.112）全部被拒。
DEFAULT_APP_VERSION = "1.0.100"
ACTIVE_APP = "qianfan-desktop-app"
APP_VERSION_ENV = "DUMATE_APP_VERSION"
# 运行时生效的客户端版本：初始为锁定值或默认值，main() 会调用 resolve_app_version。
APP_VERSION = str(
    (os.environ.get(APP_VERSION_ENV, "") or "").strip() or DEFAULT_APP_VERSION
)


def build_user_agent(version: str, app: Optional[str] = None) -> str:
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "%s/%s Chrome/150.0.7871.114 Electron/43.1.1 Safari/537.36"
        % (app or ACTIVE_APP, version)
    )


USER_AGENT = build_user_agent(APP_VERSION)
# 渠道号来自官方桌面客户端指纹，与 dumate-version 一起构成客户端标识。
DUMATE_CHANNEL = "1064598n"

# 官方「个人版更新动态」页：百度每次发新版都会在这里更新，是最新客户端
# 版本号的权威来源。签到前抓它解析出最新版本，让 dumate-version 头自动
# 跟随百度发版，避免每次升级都要人工改 DUMATE_APP_VERSION。
# 设 DUMATE_APP_VERSION 可完全跳过抓取并锁定版本；抓取失败自动回退默认值。
APP_CHANGELOG_URL_ENV = "DUMATE_APP_CHANGELOG_URL"
DEFAULT_APP_CHANGELOG_URL = "https://cloud.baidu.com/doc/Dumate/s/cmmu7shvw"
APP_AUTO_VERSION_ENV = "DUMATE_APP_AUTO_VERSION"
# 服务端版本门槛偶尔领先官方更新页；遇到 VERSION_TOO_OLD 时自动向上探测 N 个小版本
MAX_VERSION_BUMPS = 2

# 410105 自愈：候选「域 × 客户端形状 × 版本」矩阵（与 scripts/probe_checkin.py 共用）
# 第一项为 2026-12-30 实测通过组合；其余为官方发版后的常见组合。
PROFILE_CANDIDATES: tuple[tuple[str, str, str], ...] = (
    ("https://console.bce.baidu.com", "qianfan-desktop-app", "1.0.100"),
    ("https://console.bce.baidu.com", "qianfan-desktop-app", "1.0.105"),
    ("https://console.bce.baidu.com", "qianfan-desktop-app", "1.0.106"),
    ("https://console.bce.baidu.com", "qianfan-desktop-app", "1.0.107"),
    ("https://console.bce.baidu.com", "DuMate", "1.0.105"),
    ("https://dumate.baidu.com", "qianfan-desktop-app", "1.0.105"),
    ("https://www.dumate.cn", "qianfan-desktop-app", "1.0.105"),
)
PROFILE_PATH = Path(__file__).resolve().parent / ".dumate-profile.json"
# 运行时生效的客户端形状，_apply_profile 会更新它们
ACTIVE_PROFILE: dict[str, str] = {}
BASE_URL_OVERRIDE = ""
REFERER_PATH = "/app"


def _version_tuple(text: str) -> tuple[int, int, int]:
    """Parse 'x.y.z' into an int tuple; returns (0,0,0) when unparsable."""
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)$", str(text or "").strip())
    if not match:
        return (0, 0, 0)
    return tuple(int(part) for part in match.groups())


def parse_latest_app_version(html: str) -> Optional[str]:
    """Return the newest v1.0.N version listed on the official changelog page."""
    numbers = {
        int(match)
        for match in re.findall(r"v1\.0\.(\d+)", str(html or ""))
    }
    if not numbers:
        return None
    return "1.0.%d" % max(numbers)


def resolve_app_version(env: Optional[Mapping[str, str]] = None) -> str:
    """Decide the client version to send, auto-following the official changelog.

    Priority:
      1. DUMATE_APP_VERSION explicitly set  -> use it, skip network entirely.
      2. otherwise fetch the official changelog and use its newest version.
      3. any failure -> fall back to DEFAULT_APP_VERSION (never worse than before).
    """
    values = os.environ if env is None else env
    pinned = str(values.get(APP_VERSION_ENV, "") or "").strip()
    if pinned:
        return pinned
    # 默认不跟随官方更新页：更新页版本号（1.0.105）与签到门禁所需客户端形状脱节，
    # 实测 1.0.100 + qianfan-desktop-app UA 才能过；仅显式设 DUMATE_APP_AUTO_VERSION=1 才抓取。
    if str(values.get(APP_AUTO_VERSION_ENV, "") or "").strip().lower() not in ("1", "true", "yes"):
        return DEFAULT_APP_VERSION
    url = str(values.get(APP_CHANGELOG_URL_ENV, "") or "").strip() or DEFAULT_APP_CHANGELOG_URL
    try:
        response = requests.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept": "text/html",
            },
            timeout=REQUEST_TIMEOUT,
        )
        if 200 <= response.status_code < 300:
            latest = parse_latest_app_version(response.text)
            if latest and _version_tuple(latest) > _version_tuple(DEFAULT_APP_VERSION):
                return latest
    except Exception:
        pass
    return DEFAULT_APP_VERSION


def _apply_app_version(version: str) -> str:
    """Make `version` the client version used by every subsequent request."""
    global APP_VERSION, USER_AGENT
    APP_VERSION = version
    USER_AGENT = build_user_agent(version)
    return APP_VERSION


class ConfigError(ValueError):
    """Configuration or credential input error."""


class APIError(RuntimeError):
    """Classified request failure."""

    def __init__(
        self,
        result: str,
        message: str,
        *,
        http_status: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.result = result
        self.message = message
        self.http_status = http_status


@dataclass(frozen=True)
class CookieValue:
    name: str
    value: str


def emit(payload: Mapping[str, Any]) -> None:
    """Write one machine-readable JSON line."""
    print(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
        flush=True,
    )


def _redact(value: Any, secrets: Sequence[str]) -> str:
    text = str(value)
    unique: list[str] = []
    for secret in secrets:
        secret = str(secret or "")
        if secret and secret not in unique:
            unique.append(secret)
    for secret in sorted(unique, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return text


def _safe_label(raw: str, index: int) -> str:
    text = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", " ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "account_%d" % index
    if re.fullmatch(r"1\d{10}", text):
        return text[:3] + "****" + text[-4:]
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
        local, domain = text.split("@", 1)
        return (local[:1] or "*") + "***@" + domain
    if len(text) > 64:
        text = text[:61] + "..."
    return text


def _split_cookie_pairs(raw: str) -> list[CookieValue]:
    """Parse a Cookie header while respecting quoted semicolons."""
    pairs: list[CookieValue] = []
    current: list[str] = []
    quoted = False
    escaped = False
    for char in str(raw or ""):
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\" and quoted:
            current.append(char)
            escaped = True
            continue
        if char == '"':
            quoted = not quoted
            current.append(char)
            continue
        if char == ";" and not quoted:
            part = "".join(current).strip()
            current = []
            if part:
                pairs.append(_parse_cookie_pair(part))
            continue
        current.append(char)
    part = "".join(current).strip()
    if part:
        pairs.append(_parse_cookie_pair(part))

    deduplicated: dict[str, CookieValue] = {}
    for item in pairs:
        deduplicated[item.name] = item
    return list(deduplicated.values())


def _parse_cookie_pair(part: str) -> CookieValue:
    if "=" not in part:
        raise ConfigError("cookie contains a segment without '='")
    name, value = part.split("=", 1)
    name = name.strip()
    value = value.strip()
    if not name:
        raise ConfigError("cookie contains an empty name")
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        value = value[1:-1]
    if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
        raise ConfigError("cookie contains a newline")
    return CookieValue(name=name, value=value)


def parse_cookie(raw: str) -> list[CookieValue]:
    """Parse and validate one account cookie."""
    text = str(raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    cookies = _split_cookie_pairs(text)
    if not cookies:
        raise ConfigError("cookie is empty")
    names = {item.name for item in cookies}
    if "bce-sessionid" not in names:
        raise ConfigError("cookie is missing bce-sessionid")
    return cookies


def cookie_header(cookies: Sequence[CookieValue]) -> str:
    """Serialize cookies using DuMate's quoting rules."""
    rendered: list[str] = []
    for item in cookies:
        value = item.value
        if re.search(r"[:|;=\s]", value):
            value = '"' + value.replace('"', '\\"') + '"'
        rendered.append(item.name + "=" + value)
    return "; ".join(rendered)


def csrf_token(cookies: Sequence[CookieValue]) -> str:
    for item in cookies:
        if item.name == "bce-user-info":
            return item.value
    return ""


def load_accounts(
    env: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Load isolated accounts without printing credential values."""
    values = os.environ if env is None else env
    raw = str(values.get(COOKIES_ENV, "") or "").strip()
    if not raw:
        raw = str(values.get(COOKIE_ENV, "") or "").strip()
    if not raw:
        configured_path = str(values.get(COOKIE_FILE_ENV, "") or "").strip()
        path = (
            configured_path
            if configured_path
            else os.path.join(os.path.expanduser("~"), ".dumate-cookies")
        )
        if configured_path or os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = handle.read().strip()
            except OSError as exc:
                raise ConfigError("cannot read DUMATE_COOKIE_FILE: %s" % exc) from exc
            if raw.upper().startswith(COOKIES_ENV + "="):
                raw = raw.split("=", 1)[1].strip()
    if not raw:
        raise ConfigError(
            "DUMATE_COOKIES, DUMATE_COOKIE, or DUMATE_COOKIE_FILE is not configured"
        )

    if "\n" in raw or "\r" in raw:
        parts = re.split(r"[\r\n]+", raw)
    else:
        parts = re.split(r"\s+&\s+", raw)
    parts = [part.strip() for part in parts if part.strip()]
    if not parts:
        raise ConfigError("no accounts found in DUMATE_COOKIES")

    accounts: list[dict[str, Any]] = []
    for index, part in enumerate(parts, 1):
        label = "account_%d" % index
        cookie_text = part
        # 备注分隔符 "|" 只认出现在第一个 "=" 之前的那个：
        # DuMate 的 bce-user-info 值本身就可能含 "|"，天真的 part.split("|", 1)
        # 会把 Cookie 串从中间截断，导致后续报 "cookie is missing bce-sessionid"。
        if "|" in part:
            head, _, tail = part.partition("|")
            if "=" not in head and tail.strip():
                label = _safe_label(head, index)
                cookie_text = tail.strip()
        try:
            cookies = parse_cookie(cookie_text)
        except ConfigError as exc:
            raise ConfigError("account %d: %s" % (index, exc)) from exc
        accounts.append(
            {
                "note": label,
                "cookies": cookies,
                "cookie_header": cookie_header(cookies),
                "csrf": csrf_token(cookies),
            }
        )
    return accounts


def _normalize_base_url(base_url: str) -> str:
    text = str(base_url or "").strip().rstrip("/")
    if not text.startswith("https://") and not text.startswith("http://"):
        raise ConfigError("DUMATE_BASE_URL must be an http(s) URL")
    return text


def resolve_base_url(env: Optional[Mapping[str, str]] = None) -> str:
    values = os.environ if env is None else env
    if BASE_URL_OVERRIDE:
        return _normalize_base_url(BASE_URL_OVERRIDE)
    return _normalize_base_url(values.get(BASE_URL_ENV, DEFAULT_BASE_URL))


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Accept": "application/json",
            "Accept-Language": "zh-CN",
            "User-Agent": build_user_agent(APP_VERSION),
            "dumate-version": APP_VERSION,
            "X-Dumate-Client-Type": "desktop",
            "X-Dumate-Channel": DUMATE_CHANNEL,
        }
    )
    return session


def _response_text(response: Any) -> str:
    text = getattr(response, "text", "")
    if text:
        return str(text)
    try:
        return json.dumps(response.json(), ensure_ascii=False)
    except Exception:
        return ""


def _looks_like_login_html(text: str) -> bool:
    head = str(text or "")[:1000].lower()
    return any(
        marker in head
        for marker in (
            "<!doctype html",
            "<html",
            "登录",
            "login.bce.baidu.com",
        )
    )


ROTATABLE_COOKIES = ("bce-sessionid", "bce-user-info")


def _capture_set_cookie(session: requests.Session, response: Any) -> None:
    """捕获服务端通过 Set-Cookie 下发的滑动续期 cookie（不打印明文）。"""
    jar = getattr(response, "cookies", None)
    if jar is None:
        return
    rotated = getattr(session, "_dumate_rotated", None)
    if not isinstance(rotated, dict):
        rotated = {}
        setattr(session, "_dumate_rotated", rotated)
    for name in ROTATABLE_COOKIES:
        try:
            value = jar.get(name)
        except Exception:
            value = None
        if value:
            rotated[name] = value


def _rotated_cookie_header(
    account: Mapping[str, Any],
    rotated: Optional[Mapping[str, str]],
) -> Optional[str]:
    """把新下发的 cookie 值合并回原 cookie_header；无变化返回 None。"""
    if not rotated:
        return None
    cookies = account.get("cookies", [])
    parts: list[CookieValue] = []
    changed = False
    present: set[str] = set()
    if isinstance(cookies, Iterable):
        for item in cookies:
            if not isinstance(item, CookieValue):
                continue
            value = rotated.get(item.name, item.value)
            if value != item.value:
                changed = True
            present.add(item.name)
            parts.append(CookieValue(name=item.name, value=value))
    for name, value in rotated.items():
        if name not in present and value:
            parts.append(CookieValue(name=name, value=value))
            changed = True
    if not changed:
        return None
    return cookie_header(parts)


def _request_json(
    session: requests.Session,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    secrets: Sequence[str],
    json_body: Optional[Mapping[str, Any]] = None,
    _bumped: int = 0,
) -> tuple[Any, int]:
    try:
        if method == "GET":
            response = session.get(
                url,
                headers=dict(headers),
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
        else:
            response = session.post(
                url,
                headers=dict(headers),
                json=dict(json_body or {}),
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
    except requests.RequestException as exc:
        raise APIError(
            "NETWORK_ERROR",
            "network request failed: %s" % _redact(exc, secrets),
        ) from exc
    except Exception as exc:
        raise APIError(
            "NETWORK_ERROR",
            "network request failed: %s" % _redact(exc, secrets),
        ) from exc

    status_code = int(getattr(response, "status_code", 0) or 0)
    _capture_set_cookie(session, response)
    text = _response_text(response)
    if 300 <= status_code < 400:
        location = ""
        headers_obj = getattr(response, "headers", {}) or {}
        try:
            location = str(headers_obj.get("Location", "") or "")
        except Exception:
            location = ""
        if "login" in location.lower():
            raise APIError(
                "AUTH_EXPIRED",
                "login session expired (HTTP %d redirect)" % status_code,
                http_status=status_code,
            )
        raise APIError(
            "REDIRECT",
            "request was redirected (HTTP %d)" % status_code,
            http_status=status_code,
        )
    if status_code in (401, 403):
        raise APIError(
            "AUTH_EXPIRED",
            "login session is invalid or expired (HTTP %d)" % status_code,
            http_status=status_code,
        )
    if status_code == 429:
        raise APIError(
            "RATE_LIMITED",
            "request was rate limited (HTTP %d)" % status_code,
            http_status=status_code,
        )
    if not 200 <= status_code < 300:
        raise APIError(
            "HTTP_ERROR",
            "request failed (HTTP %d)" % status_code,
            http_status=status_code,
        )

    content_type = ""
    headers_obj = getattr(response, "headers", {}) or {}
    try:
        content_type = str(headers_obj.get("Content-Type", "") or "").lower()
    except Exception:
        content_type = ""
    if "text/html" in content_type or _looks_like_login_html(text):
        raise APIError(
            "AUTH_EXPIRED",
            "login session expired; server returned a login page",
            http_status=status_code,
        )

    try:
        payload = response.json()
    except Exception as exc:
        raise APIError(
            "INVALID_JSON",
            "response is not JSON: %s" % _redact(exc, secrets),
            http_status=status_code,
        ) from exc
    if not isinstance(payload, Mapping):
        raise APIError(
            "INVALID_RESPONSE",
            "response is not a JSON object",
            http_status=status_code,
        )

    message = str(
        payload.get("message")
        or payload.get("msg")
        or payload.get("detail")
        or ""
    )
    code = payload.get("code")
    failed = payload.get("success") is False
    if code not in (None, 0, "0") or failed:
        if re.search(r"登录|重新登录|login|expired", message, re.IGNORECASE):
            raise APIError(
                "AUTH_EXPIRED",
                _redact(message or "login session expired", secrets),
                http_status=status_code,
            )
        detail = message or "code=%s" % code
        if re.search(r"版本.*(更新|升级)|更新.*版本|升级", message):
            # 服务端按 dumate-version 拒绝：官方更新页可能滞后于实际发版，
            # 自动把小版本号往上递增重试，探测到服务端门槛后沿用该版本。
            major, minor, patch = _version_tuple(APP_VERSION)
            if patch > 0 and _bumped < MAX_VERSION_BUMPS:
                next_version = "%d.%d.%d" % (major, minor, patch + 1)
                _apply_app_version(next_version)
                retry_headers = dict(headers)
                retry_headers["dumate-version"] = next_version
                retry_headers["User-Agent"] = USER_AGENT
                return _request_json(
                    session,
                    method,
                    url,
                    headers=retry_headers,
                    secrets=secrets,
                    json_body=json_body,
                    _bumped=_bumped + 1,
                )
            raise APIError(
                "VERSION_TOO_OLD",
                _redact(
                    "%s（当前客户端版本 %s，已自动跟随官方更新页并向上探测 %d 个版本；"
                    "若仍被拒请手动设 %s 为更高版本）"
                    % (detail, APP_VERSION, _bumped, APP_VERSION_ENV),
                    secrets,
                ),
                http_status=status_code,
            )
        raise APIError(
            "BUSINESS_ERROR",
            _redact(detail, secrets),
            http_status=status_code,
        )
    return payload.get("result"), status_code


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number.is_integer() else number


def _truthy(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "y"):
        return True
    if text in ("false", "0", "no", "n"):
        return False
    return None


def parse_bonus_info(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise APIError("STATUS_UNRECOGNIZED", "loginBonusInfo result is missing")
    issued = _truthy(payload.get("hasIssued"))
    points = _number(payload.get("totalPoints"))
    if issued is None:
        raise APIError(
            "STATUS_UNRECOGNIZED",
            "loginBonusInfo does not contain a boolean hasIssued",
        )
    if points is None:
        raise APIError(
            "STATUS_UNRECOGNIZED",
            "loginBonusInfo does not contain a numeric totalPoints",
        )
    times = _number(payload.get("totalTimes"))
    return {
        "has_issued": issued,
        "bonus_points": points,
        "total_times": int(times) if times is not None else None,
    }


def parse_quota(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    total = _number(payload.get("totalPoints"))
    used = _number(payload.get("usedPoints"))
    if total is None or used is None:
        return {}
    remaining = total - used
    if isinstance(remaining, float) and remaining.is_integer():
        remaining = int(remaining)
    return {
        "quota_total": total,
        "quota_used": used,
        "quota_remaining": remaining,
    }


def _device_id(account: Mapping[str, Any]) -> str:
    """按账号稳定派生桌面端设备 ID（签到写接口要求 X-Dumate-Device-Id）。

    社区 2026-12-26 实测：签到写接口按「成套桌面客户端形状」判定，缺设备 ID
    会直接返回 code=410105「您当前版本无法参加此活动，请更新成最新版本」。
    设备 ID 由会话 Cookie 派生，同一账号每次运行保持一致，无需抓真机请求头。
    """
    sid = ""
    for item in account.get("cookies") or []:
        if getattr(item, "name", "") == "bce-sessionid":
            sid = str(getattr(item, "value", ""))
            break
    if not sid:
        for item in account.get("cookies") or []:
            if getattr(item, "name", "") == "BDUSS":
                sid = str(getattr(item, "value", ""))
                break
    account_id = "dumate_" + hashlib.sha256(sid.encode()).hexdigest()[:16]
    digest = hashlib.sha256(("magpie-dumate:device:" + account_id).encode()).digest()[:16]
    buf = bytearray(digest)
    buf[6] = (buf[6] & 0x0F) | 0x40
    buf[8] = (buf[8] & 0x3F) | 0x80
    h = bytes(buf).hex()
    guid = "%s-%s-%s-%s-%s" % (h[:8], h[8:12], h[12:16], h[16:20], h[20:])
    return "1|windows." + hmac.new(guid.encode(), b"qianfan", hashlib.sha256).hexdigest()


def _apply_profile(profile: Mapping[str, str]) -> None:
    """把已验证可用的客户端形状应用到当前进程。"""
    global ACTIVE_PROFILE, ACTIVE_APP, BASE_URL_OVERRIDE, REFERER_PATH
    ACTIVE_PROFILE = dict(profile)
    ACTIVE_APP = str(profile.get("app") or ACTIVE_APP)
    BASE_URL_OVERRIDE = str(profile.get("base_url") or "")
    REFERER_PATH = str(profile.get("referer_path") or "/app")
    _apply_app_version(str(profile.get("version") or DEFAULT_APP_VERSION))


def _save_profile(profile: Mapping[str, str]) -> None:
    """把自愈得到的可用组合持久化到仓库，供后续运行直接复用。"""
    try:
        PROFILE_PATH.write_text(
            json.dumps(dict(profile), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        print("save profile failed: %s" % exc, file=sys.stderr, flush=True)


def _load_profile() -> Optional[dict[str, str]]:
    """读取上次自愈写回的客户端形状；没有则沿用代码默认值。"""
    try:
        if not PROFILE_PATH.is_file():
            return None
        data = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        base = str(data.get("base_url") or "")
        app = str(data.get("app") or "")
        version = str(data.get("version") or "")
        if not (base.startswith(("https://", "http://")) and app and re.match(r"^\d+\.\d+\.\d+$", version)):
            return None
        profile = {
            "base_url": base,
            "app": app,
            "version": version,
            "referer_path": str(data.get("referer_path") or "/app"),
        }
        _apply_profile(profile)
        return profile
    except (OSError, ValueError):
        return None


def headers_for_profile(
    profile: Mapping[str, str],
    account: Mapping[str, Any],
    *,
    base_url: str = "",
    post: bool = False,
) -> dict[str, str]:
    """按指定客户端形状构造完整桌面头（日常签到与手动探针共用）。"""
    version = str(profile.get("version") or APP_VERSION)
    app = str(profile.get("app") or ACTIVE_APP)
    base = base_url or str(profile.get("base_url") or resolve_base_url())
    referer_path = str(profile.get("referer_path") or "/app")
    csrf = str(account.get("csrf", "") or "")
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "User-Agent": build_user_agent(version, app),
        "dumate-version": version,
        "X-Dumate-Client-Type": "desktop",
        "X-Dumate-Device-Id": _device_id(account),
        "X-Dumate-Channel": DUMATE_CHANNEL,
        "Origin": base,
        "Referer": base + referer_path,
        "Cookie": str(account["cookie_header"]),
        "X-Requested-With": "XMLHttpRequest",
    }
    if csrf:
        headers["csrftoken"] = csrf
    if post:
        if not csrf:
            raise ConfigError(
                "cookie is missing bce-user-info, required as the csrftoken"
            )
        headers["Content-Type"] = "application/json"
    return headers


def autodetect_profile(
    account: Optional[Mapping[str, Any]] = None,
    secrets: Optional[Sequence[str]] = None,
    session_factory: Callable[[], requests.Session] = make_session,
) -> Optional[dict[str, str]]:
    """410105 自愈：按候选矩阵只读探测，命中可用组合后应用并写回仓库。"""
    if account is None:
        account = load_accounts()[0]
    secrets = secrets or _account_secrets(account)
    session = session_factory()
    try:
        for base, app, version in PROFILE_CANDIDATES:
            profile = {
                "base_url": base,
                "app": app,
                "version": version,
                "referer_path": "/app",
            }
            headers = headers_for_profile(profile, account, base_url=base, post=False)
            try:
                response = session.get(
                    base + LOGIN_BONUS_INFO_PATH,
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=False,
                )
                payload = response.json()
            except Exception:
                continue
            if not isinstance(payload, Mapping):
                continue
            if payload.get("success") is False or str(payload.get("code")) not in ("0", "None"):
                continue
            _apply_profile(profile)
            _save_profile(profile)
            print(
                "auto-detected Dumate profile: %s | %s | %s" % (base, app, version),
                file=sys.stderr,
                flush=True,
            )
            return profile
    finally:
        close = getattr(session, "close", None)
        if callable(close):
            close()
    return None


def _headers(
    account: Mapping[str, Any],
    *,
    base_url: str,
    post: bool,
) -> dict[str, str]:
    profile = {
        "base_url": base_url,
        "app": ACTIVE_APP,
        "version": APP_VERSION,
        "referer_path": REFERER_PATH,
    }
    return headers_for_profile(profile, account, base_url=base_url, post=post)


def _touch_user_info(
    session: requests.Session,
    base_url: str,
    account: Mapping[str, Any],
    secrets: Sequence[str],
) -> Optional[int]:
    """Read user info to trigger the server-side daily_login_grant (+100).

    The 100-point same-day package is lazily granted on the first
    ``GET /api/dumate/user/info`` of the day (verified 2026-12-29); the
    script previously never called this endpoint, so the package only
    appeared when the desktop client / points page happened to be opened.
    Failures are non-fatal: the main login-bonus claim still runs.
    """
    try:
        _, status = _request_json(
            session,
            "GET",
            base_url + USER_INFO_PATH,
            headers=_headers(account, base_url=base_url, post=False),
            secrets=secrets,
        )
        return status
    except APIError as exc:
        return exc.http_status


def _read_bonus_info(
    session: requests.Session,
    base_url: str,
    account: Mapping[str, Any],
    secrets: Sequence[str],
) -> tuple[dict[str, Any], int]:
    payload, status = _request_json(
        session,
        "GET",
        base_url + LOGIN_BONUS_INFO_PATH,
        headers=_headers(account, base_url=base_url, post=False),
        secrets=secrets,
    )
    return parse_bonus_info(payload), status


def _read_quota(
    session: requests.Session,
    base_url: str,
    account: Mapping[str, Any],
    secrets: Sequence[str],
) -> tuple[dict[str, Any], Optional[int], Optional[str]]:
    try:
        payload, status = _request_json(
            session,
            "GET",
            base_url + QUOTA_OVERVIEW_PATH,
            headers=_headers(account, base_url=base_url, post=False),
            secrets=secrets,
        )
        return parse_quota(payload), status, None
    except APIError as exc:
        return {}, exc.http_status, exc.message


def _result(
    account: Mapping[str, Any],
    result: str,
    ok: bool,
    message: str,
    *,
    http_status: Optional[int] = None,
    claimed: bool = False,
    before: Optional[Mapping[str, Any]] = None,
    after: Optional[Mapping[str, Any]] = None,
    credit: Optional[float] = None,
    quota: Optional[Mapping[str, Any]] = None,
    quota_error: Optional[str] = None,
) -> dict[str, Any]:
    before = before or {}
    after = after or {}
    payload: dict[str, Any] = {
        "account": str(account.get("note", "account")),
        "provider": PROVIDER,
        "result": result,
        "ok": ok,
        "message": message,
        "http_status": http_status,
        "claimed": claimed,
        "before_has_issued": before.get("has_issued"),
        "after_has_issued": after.get("has_issued"),
        "bonus_points_before": before.get("bonus_points"),
        "bonus_points_after": after.get("bonus_points"),
        "credit": credit,
        "total_times": (after or before).get("total_times"),
    }
    if quota:
        payload.update(dict(quota))
    if quota_error:
        payload["quota_error"] = quota_error
    return payload


def check_account(
    account: Mapping[str, Any],
    *,
    mode: str = "claim",
    base_url: Optional[str] = None,
    session_factory: Callable[[], requests.Session] = make_session,
    _autodetected: bool = False,
) -> dict[str, Any]:
    """Process one account without leaking its credentials."""
    session = None

    def finish(result: dict[str, Any]) -> dict[str, Any]:
        rotated = getattr(session, "_dumate_rotated", None) if session is not None else None
        new_header = _rotated_cookie_header(account, rotated)
        if new_header:
            result["new_cookie"] = new_header
            result["cookie_rotated"] = True
        return result

    try:
        resolved_base_url = _normalize_base_url(base_url or resolve_base_url())
    except ConfigError as exc:
        return finish(_result(account, "CONFIG_ERROR", False, str(exc)))

    secrets = [
        str(account.get("cookie_header", "")),
        str(account.get("csrf", "")),
    ]
    cookies = account.get("cookies", [])
    if isinstance(cookies, Iterable):
        for item in cookies:
            if isinstance(item, CookieValue):
                secrets.extend([item.value, item.name + "=" + item.value])

    if mode == "claim" and not str(account.get("csrf", "") or ""):
        return finish(_result(
            account,
            "CREDENTIAL_INCOMPLETE",
            False,
            "cookie is missing bce-user-info, required as the csrftoken",
        ))

    try:
        session = session_factory()
        _touch_user_info(
            session,
            resolved_base_url,
            account,
            secrets,
        )
        before, before_status = _read_bonus_info(
            session,
            resolved_base_url,
            account,
            secrets,
        )
        quota, _, quota_error = _read_quota(
            session,
            resolved_base_url,
            account,
            secrets,
        )
        if before["has_issued"]:
            return finish(_result(
                account,
                "ALREADY_CLAIMED",
                True,
                "today's login bonus was already issued",
                http_status=before_status,
                claimed=True,
                before=before,
                after=before,
                quota=quota,
                quota_error=quota_error,
            ))
        if mode == "query":
            return finish(_result(
                account,
                "AVAILABLE",
                True,
                "today's login bonus is available",
                http_status=before_status,
                before=before,
                after=before,
                quota=quota,
                quota_error=quota_error,
            ))

        _, claim_status = _request_json(
            session,
            "POST",
            resolved_base_url + LOGIN_BONUS_CLAIM_PATH,
            headers=_headers(
                account,
                base_url=resolved_base_url,
                post=True,
            ),
            secrets=secrets,
            json_body={},
        )
        after, after_status = _read_bonus_info(
            session,
            resolved_base_url,
            account,
            secrets,
        )
        quota, _, quota_error = _read_quota(
            session,
            resolved_base_url,
            account,
            secrets,
        )

        if not after["has_issued"]:
            return finish(_result(
                account,
                "CLAIM_NOT_APPLIED",
                False,
                "claim request returned success but hasIssued is still false",
                http_status=after_status,
                before=before,
                after=after,
                quota=quota,
                quota_error=quota_error,
            ))

        delta = _number(after["bonus_points"]) - _number(before["bonus_points"])
        if delta is None or delta <= 0:
            return finish(_result(
                account,
                "CREDIT_UNCONFIRMED",
                False,
                "hasIssued is true, but totalPoints did not increase",
                http_status=after_status,
                before=before,
                after=after,
                quota=quota,
                quota_error=quota_error,
            ))
        if isinstance(delta, float) and delta.is_integer():
            delta = int(delta)
        return finish(_result(
            account,
            "CLAIMED",
            True,
            "login bonus confirmed by hasIssued and a positive points delta",
            http_status=after_status or claim_status,
            claimed=True,
            before=before,
            after=after,
            credit=delta,
            quota=quota,
            quota_error=quota_error,
        ))
    except APIError as exc:
        if exc.result == "VERSION_TOO_OLD" and not _autodetected:
            profile = autodetect_profile(account, secrets, session_factory=session_factory)
            if profile:
                return check_account(
                    account,
                    mode=mode,
                    base_url=base_url,
                    session_factory=session_factory,
                    _autodetected=True,
                )
        return finish(_result(
            account,
            exc.result,
            False,
            exc.message,
            http_status=exc.http_status,
        ))
    except ConfigError as exc:
        return finish(_result(account, "CONFIG_ERROR", False, str(exc)))
    except Exception as exc:
        return finish(_result(
            account,
            "UNEXPECTED_ERROR",
            False,
            "unexpected error: %s" % _redact(exc, secrets),
        ))
    finally:
        close = getattr(session, "close", None)
        if callable(close):
            close()


def _account_secrets(account: Mapping[str, Any]) -> list[str]:
    secrets = [
        str(account.get("cookie_header", "")),
        str(account.get("csrf", "")),
    ]
    cookies = account.get("cookies", [])
    if isinstance(cookies, Iterable):
        for item in cookies:
            if isinstance(item, CookieValue):
                secrets.extend([item.value, item.name + "=" + item.value])
    return secrets


def lottery_enabled(values: Optional[Mapping[str, str]] = None) -> bool:
    """抽奖默认关闭，需显式 DUMATE_LOTTERY=1 开启（workflow 里已默认传 1）。

    这样上游原有行为（只领登录奖励）不受影响，测试也不需要额外的假响应。
    """
    v = os.environ if values is None else values
    return str(v.get(LOTTERY_ENV, "") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def run_lottery(
    account: Mapping[str, Any],
    *,
    base_url: str,
    session_factory: Callable[[], requests.Session] = make_session,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """把当前可用的抽奖次数全部抽掉。

    积分类奖品（POINTS）由服务端直接入账，无需 claim；
    实物/会员类奖品需要 contact（收货或联系方式）才会调用 claim 接口，
    未配置 DUMATE_CONTACT 时标记为需人工领取，并让整轮触发一次通知。
    """
    values = os.environ if env is None else env
    label = str(account.get("note", "account"))
    out: dict[str, Any] = {
        "account": label,
        "provider": PROVIDER,
        "ok": True,
        "skipped": False,
        "remaining_before": None,
        "remaining_after": None,
        "draws": [],
        "errors": [],
        "needs_action": False,
    }
    if not lottery_enabled(values):
        out["skipped"] = True
        out["message"] = "lottery disabled by %s" % LOTTERY_ENV
        return out

    contact = str(values.get(LOTTERY_CONTACT_ENV, "") or "").strip()
    secrets = _account_secrets(account)
    session = None
    try:
        session = session_factory()
        payload, _ = _request_json(
            session,
            "GET",
            base_url + LOTTERY_STATUS_PATH,
            headers=_headers(account, base_url=base_url, post=False),
            secrets=secrets,
        )
        # _request_json 已返回信封里的 result
        result = payload if isinstance(payload, Mapping) else None
        if not isinstance(result, dict):
            raise APIError("BAD_RESPONSE", "draw status response has no result")
        remaining = int(result.get("remaining_draws") or 0)
        out["remaining_before"] = remaining
        out["prizes_pool_size"] = len(result.get("prizes") or [])

        attempts = 0
        while remaining > 0 and attempts < LOTTERY_MAX_DRAWS:
            attempts += 1
            try:
                payload, _ = _request_json(
                    session,
                    "POST",
                    base_url + LOTTERY_DRAW_PATH,
                    headers=_headers(account, base_url=base_url, post=True),
                    secrets=secrets,
                    json_body={
                        "x-bce-request-id": str(uuid.uuid4()),
                        "source": "web",
                    },
                )
            except APIError as exc:
                out["errors"].append("draw failed: %s" % exc)
                out["ok"] = False
                break
            drawn = payload if isinstance(payload, Mapping) else None
            if not isinstance(drawn, dict):
                out["errors"].append("draw response has no result")
                out["ok"] = False
                break

            prize_type = str(drawn.get("prize_type") or "").upper()
            record_id = drawn.get("draw_record_id")
            draw: dict[str, Any] = {
                "prize_id": drawn.get("prize_id"),
                "prize_name": drawn.get("prize_name"),
                "prize_type": prize_type,
                "prize_value": drawn.get("prize_value"),
                "record_id": record_id,
            }
            if prize_type in ("", "POINTS"):
                draw["claimed"] = True  # 积分由服务端直接入账
            elif contact and record_id:
                try:
                    _request_json(
                        session,
                        "POST",
                        base_url + LOTTERY_CLAIM_PATH,
                        headers=_headers(account, base_url=base_url, post=True),
                        secrets=secrets,
                        json_body={"draw_record_id": record_id, "contact": contact},
                    )
                    draw["claimed"] = True
                except APIError as exc:
                    draw["claimed"] = False
                    draw["claim_error"] = str(exc)
                    out["needs_action"] = True
            else:
                draw["claimed"] = False
                draw["claim_error"] = (
                    "needs manual claim: set %s to auto-claim" % LOTTERY_CONTACT_ENV
                )
                out["needs_action"] = True

            out["draws"].append(draw)
            nxt = drawn.get("remaining_draws")
            remaining = int(nxt) if nxt is not None else max(0, remaining - 1)

        out["remaining_after"] = remaining
        out["message"] = "drew %d time(s)" % len(out["draws"])
    except APIError as exc:
        out["ok"] = False
        out["errors"].append(str(exc))
        out["message"] = str(exc)
    except Exception as exc:  # keep the account loop alive
        out["ok"] = False
        out["errors"].append("unexpected: %s" % exc)
        out["message"] = "unexpected: %s" % exc
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
    return out


def run_accounts(
    accounts: Sequence[Mapping[str, Any]],
    *,
    mode: str = "claim",
    base_url: Optional[str] = None,
    session_factory: Callable[[], requests.Session] = make_session,
    output: Callable[[Mapping[str, Any]], None] = emit,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for account in accounts:
        result = check_account(
            account,
            mode=mode,
            base_url=base_url,
            session_factory=session_factory,
        )
        results.append(result)
        output(result)
    return results


def build_summary(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    success = sum(1 for result in results if result.get("ok") is True)
    return {
        "provider": PROVIDER,
        "accounts": len(results),
        "success": success,
        "failed": len(results) - success,
        "claimed_now": sum(
            1 for result in results if result.get("result") == "CLAIMED"
        ),
        "already_claimed": sum(
            1 for result in results if result.get("result") == "ALREADY_CLAIMED"
        ),
        "results": [dict(result) for result in results],
    }


def _notification_text(summary: Mapping[str, Any]) -> str:
    lines = [
        "DuMate Daily",
        "账号: %s  成功: %s  失败: %s"
        % (summary.get("accounts"), summary.get("success"), summary.get("failed")),
    ]
    for result in summary.get("results", []):
        credit = result.get("credit")
        suffix = " +%s" % credit if credit not in (None, "", 0) else ""
        lines.append(
            "%s: %s%s"
            % (result.get("account"), result.get("result"), suffix)
        )

    lottery = summary.get("lottery") or []
    if lottery:
        lines.append("")
        lines.append("抽奖次数: %s" % (summary.get("lottery_draws") or 0))
        for item in lottery:
            if item.get("skipped"):
                lines.append("%s: 抽奖已关闭" % item.get("account"))
                continue
            draws = item.get("draws") or []
            if not draws:
                reason = "; ".join(item.get("errors") or []) or "无可用次数"
                lines.append("%s: 未抽奖（%s）" % (item.get("account"), reason))
                continue
            names = []
            for d in draws:
                tag = d.get("prize_name") or d.get("prize_id")
                if not d.get("claimed", True):
                    tag = "%s[待领取]" % tag
                names.append(str(tag))
            lines.append("%s: %s" % (item.get("account"), "、".join(names)))
    if summary.get("needs_action"):
        lines.append("")
        lines.append("注意：有实物/会员奖品待领取，请到 DuMate 成长计划页面手动登记。")
    return "\n".join(lines)


def _post_notification(url: str, payload: Mapping[str, Any]) -> bool:
    try:
        response = requests.post(url, json=dict(payload), timeout=REQUEST_TIMEOUT)
        if not 200 <= int(response.status_code) < 300:
            return False
        # 飞书等渠道失败时同样返回 HTTP 200，必须看响应体里的业务码。
        # 各渠道成功码不一：飞书/企业微信/Server酱 = 0，pushplus/Bark = 200，WxPusher = 1000
        try:
            body = response.json()
        except ValueError:
            return True
        if isinstance(body, dict):
            for key in ("code", "StatusCode", "errcode"):
                if key in body:
                    try:
                        return int(body.get(key) or 0) in (0, 200, 1000)
                    except (TypeError, ValueError):
                        return True
        return True
    except requests.RequestException:
        return False


def send_notifications(
    title: str,
    content: str,
    env: Optional[Mapping[str, str]] = None,
) -> list[str]:
    """Send to every configured channel; failures are returned, not raised."""
    values = os.environ if env is None else env
    failures: list[str] = []

    pushplus = str(values.get("PUSHPLUS_TOKEN", "") or "").strip()
    if pushplus:
        ok = _post_notification(
            "https://www.pushplus.plus/send",
            {
                "token": pushplus,
                "title": title,
                "content": content,
                "template": "txt",
            },
        )
        if not ok:
            failures.append("pushplus")

    bark = str(values.get("BARK_URL", "") or "").strip().rstrip("/")
    if bark:
        ok = _post_notification(
            bark,
            {"title": title, "body": content, "group": "DuMate Daily"},
        )
        if not ok:
            failures.append("bark")

    wx_token = str(values.get("WXPUSHER_APP_TOKEN", "") or "").strip()
    wx_uids = [
        item.strip()
        for item in re.split(r"[,;\s]+", values.get("WXPUSHER_UID", "") or "")
        if item.strip()
    ]
    if wx_token and wx_uids:
        ok = _post_notification(
            "https://wxpusher.zjiecode.com/api/send/message",
            {
                "appToken": wx_token,
                "content": content,
                "summary": title[:99],
                "contentType": 1,
                "uids": wx_uids,
            },
        )
        if not ok:
            failures.append("wxpusher")

    serverchan = str(values.get("SERVERCHAN_SENDKEY", "") or "").strip()
    if serverchan:
        url = "https://sctapi.ftqq.com/%s.send" % quote_plus(serverchan)
        ok = _post_notification(url, {"title": title, "desp": content})
        if not ok:
            failures.append("serverchan")

    wecom = str(values.get("WECOM_WEBHOOK", "") or "").strip()
    if wecom:
        ok = _post_notification(
            wecom,
            {"msgtype": "text", "text": {"content": title + "\n" + content}},
        )
        if not ok:
            failures.append("wecom")

    dingtalk = str(values.get("DINGTALK_WEBHOOK", "") or "").strip()
    if dingtalk:
        secret = str(values.get("DINGTALK_SECRET", "") or "").strip()
        if secret:
            timestamp = str(int(time.time() * 1000))
            signing = timestamp + "\n" + secret
            digest = hmac.new(
                secret.encode("utf-8"),
                signing.encode("utf-8"),
                hashlib.sha256,
            ).digest()
            sign = quote_plus(base64.b64encode(digest).decode("utf-8"))
            separator = "&" if "?" in dingtalk else "?"
            dingtalk += separator + "timestamp=" + timestamp + "&sign=" + sign
        ok = _post_notification(
            dingtalk,
            {
                "msgtype": "text",
                "text": {"content": title + "\n" + content},
            },
        )
        if not ok:
            failures.append("dingtalk")

    generic = str(values.get("DUMATE_WEBHOOK_URL", "") or "").strip()
    if generic:
        ok = _post_notification(
            generic,
            {"title": title, "content": content, "provider": PROVIDER},
        )
        if not ok:
            failures.append("webhook")

    feishu = str(values.get("FEISHU_WEBHOOK", "") or "").strip()
    if feishu:
        ok = _post_notification(
            feishu,
            {
                "msg_type": "post",
                "content": {
                    "post": {
                        "zh_cn": {
                            "title": title,
                            "content": [
                                [{"tag": "text", "text": line}]
                                for line in content.splitlines()
                                if line.strip()
                            ],
                        }
                    }
                },
            },
        )
        if not ok:
            failures.append("feishu")

    return failures


def maybe_notify(
    summary: Mapping[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    disabled: bool = False,
) -> None:
    if disabled:
        return
    values = os.environ if env is None else env
    if str(values.get(NOTIFY_ENV, "1") or "1").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return
    policy = str(values.get(NOTIFY_POLICY_ENV, "always") or "always").lower()
    if (
        policy in ("fail-only", "fail_only", "failure")
        and not summary.get("failed")
        and not summary.get("lottery_failed")
        and not summary.get("needs_action")
    ):
        return
    failures = send_notifications(
        "DuMate Daily",
        _notification_text(summary),
        env=values,
    )
    if failures:
        print(
            "notification failed: " + ", ".join(failures),
            file=sys.stderr,
            flush=True,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Claim the DuMate daily login bonus with server-side readback."
    )
    parser.add_argument(
        "--query",
        "--status",
        action="store_true",
        dest="query",
        help="read status without claiming",
    )
    parser.add_argument(
        "--only",
        type=int,
        default=0,
        help="run only one 1-based account index",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="disable configured push channels for this run",
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=("status",),
        help=argparse.SUPPRESS,
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    session_factory: Callable[[], requests.Session] = make_session,
    output: Callable[[Mapping[str, Any]], None] = emit,
) -> int:
    args = build_parser().parse_args(argv)
    mode = "query" if args.query or args.action == "status" else "claim"
    # 优先使用自愈写回的客户端形状；没有时才按默认版本或官方更新页对齐。
    if not _load_profile():
        _apply_app_version(resolve_app_version(env))
    try:
        accounts = load_accounts(env)
        base_url = resolve_base_url(env)
        if args.only:
            if args.only < 1 or args.only > len(accounts):
                raise ConfigError("--only is outside the configured account range")
            accounts = [accounts[args.only - 1]]
    except ConfigError as exc:
        result = _result(
            {"note": "config"},
            "CONFIG_ERROR",
            False,
            str(exc),
        )
        summary = build_summary([result])
        output(result)
        output(summary)
        return 2

    results = run_accounts(
        accounts,
        mode=mode,
        base_url=base_url,
        session_factory=session_factory,
        output=output,
    )

    # 领完登录奖励后，把「成长计划 / 好运充能站」的抽奖次数也抽掉
    lottery: list[dict[str, Any]] = []
    if mode == "claim":
        for account in accounts:
            try:
                item = run_lottery(
                    account,
                    base_url=base_url,
                    session_factory=session_factory,
                    env=env,
                )
            except Exception as exc:  # never let lottery break the claim result
                item = {
                    "account": str(account.get("note", "account")),
                    "provider": PROVIDER,
                    "ok": False,
                    "skipped": False,
                    "draws": [],
                    "errors": ["unexpected: %s" % exc],
                    "needs_action": False,
                }
            lottery.append(item)
            output(item)

    # 若服务端下发了新的 bce-sessionid / bce-user-info，写出完整凭据供 workflow 回写 Secret。
    if any(result.get("new_cookie") for result in results) and not args.only:
        values = os.environ if env is None else env
        multi = bool(str(values.get(COOKIES_ENV, "") or "").strip())
        if multi:
            lines = []
            for account, result in zip(accounts, results):
                header = result.get("new_cookie") or str(account.get("cookie_header", ""))
                lines.append("%s|%s" % (account.get("note", "account"), header))
            payload = {COOKIES_ENV: "\n".join(lines)}
        else:
            payload = {
                COOKIE_ENV: str(
                    results[0].get("new_cookie")
                    or accounts[0].get("cookie_header", "")
                )
            }
        with open("dumate_rotated.json", "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        print("[session] 已写入 dumate_rotated.json，供 workflow 回写 Secret")

    summary = build_summary(results)
    if lottery:
        summary["lottery"] = lottery
        summary["lottery_draws"] = sum(len(item.get("draws") or []) for item in lottery)
        summary["needs_action"] = any(
            item.get("needs_action") for item in lottery
        )
        summary["lottery_failed"] = any(
            not item.get("ok", True) for item in lottery
        )
    output(summary)
    maybe_notify(
        summary,
        env=env,
        disabled=bool(args.no_notify),
    )
    if summary["failed"] != 0 or summary.get("lottery_failed"):
        return 1
    return 0


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    _configure_utf8_stdio()
    sys.exit(main())
