import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dumate_daily


COOKIE = (
    "bce-sessionid=session-secret; "
    "bce-user-info=csrf-secret; "
    "theme=dark"
)


class FakeResponse:
    def __init__(
        self,
        payload=None,
        *,
        status_code=200,
        text=None,
        headers=None,
        json_error=None,
        cookies=None,
    ):
        self.status_code = status_code
        self.payload = payload
        self.text = (
            text
            if text is not None
            else json.dumps(payload, ensure_ascii=False) if payload is not None else ""
        )
        self.headers = headers or {"Content-Type": "application/json"}
        self.json_error = json_error
        if cookies:
            self.cookies = cookies

    def json(self):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected GET")
        return self.responses.pop(0)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected POST")
        return self.responses.pop(0)

    def close(self):
        self.closed = True


class SessionFactory:
    def __init__(self, responses):
        self.responses = [list(group) for group in responses]
        self.sessions = []

    def __call__(self):
        # check_account first calls GET /api/dumate/user/info to trigger the
        # server-side daily_login_grant (+100); prepend a benign response so
        # existing per-test response sequences stay intact.
        session = FakeSession([api({"bceUserId": "test-user"})] + list(self.responses.pop(0)))
        self.sessions.append(session)
        return session


def api(payload):
    return FakeResponse(
        {
            "code": 0,
            "success": True,
            "result": payload,
        }
    )


def bonus(issued, points, times=1):
    return api(
        {
            "hasIssued": issued,
            "totalPoints": str(points),
            "totalTimes": times,
        }
    )


def quota(total, used):
    return api({"totalPoints": str(total), "usedPoints": str(used)})


def account():
    return dumate_daily.load_accounts(
        {"DUMATE_COOKIE": "账号1|" + COOKIE}
    )[0]


class DuMateDailyTests(unittest.TestCase):
    def tearDown(self):
        dumate_daily.ACTIVE_APP = "qianfan-desktop-app"
        dumate_daily.BASE_URL_OVERRIDE = ""
        dumate_daily.REFERER_PATH = "/app"
        dumate_daily.ACTIVE_PROFILE = {}
        dumate_daily._apply_app_version(dumate_daily.DEFAULT_APP_VERSION)

    def test_parse_cookie_and_csrf(self):
        cookies = dumate_daily.parse_cookie(COOKIE)
        names = {item.name: item.value for item in cookies}
        self.assertEqual("session-secret", names["bce-sessionid"])
        self.assertEqual("csrf-secret", names["bce-user-info"])
        self.assertEqual("csrf-secret", dumate_daily.csrf_token(cookies))
        self.assertIn(
            "bce-sessionid=session-secret",
            dumate_daily.cookie_header(cookies),
        )

    def test_cookie_parser_respects_quoted_semicolon(self):
        cookies = dumate_daily.parse_cookie(
            'bce-sessionid="session;secret"; bce-user-info=csrf'
        )
        rendered = dumate_daily.cookie_header(cookies)
        self.assertIn('bce-sessionid="session;secret"', rendered)
        self.assertIn("bce-user-info=csrf", rendered)

    def test_load_multiple_accounts_and_mask_phone_label(self):
        accounts = dumate_daily.load_accounts(
            {
                "DUMATE_COOKIES": (
                    "13800138000|bce-sessionid=a; bce-user-info=x\n"
                    "second|bce-sessionid=b; bce-user-info=y"
                )
            }
        )
        self.assertEqual(2, len(accounts))
        self.assertEqual("138****8000", accounts[0]["note"])
        self.assertEqual("second", accounts[1]["note"])

    def test_cookie_file_is_supported_without_printing_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cookies.txt"
            path.write_text(
                "DUMATE_COOKIES=file-account|" + COOKIE + "\n",
                encoding="utf-8",
            )
            accounts = dumate_daily.load_accounts(
                {"DUMATE_COOKIE_FILE": str(path)}
            )
        self.assertEqual(1, len(accounts))
        self.assertEqual("file-account", accounts[0]["note"])
        self.assertIn("bce-sessionid=session-secret", accounts[0]["cookie_header"])

    def test_claim_requires_positive_points_delta(self):
        factory = SessionFactory(
            [
                [
                    bonus(False, 100, 5),
                    quota(1000, 200),
                    api(True),
                    bonus(True, 150, 6),
                    quota(1050, 200),
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("CLAIMED", result["result"])
        self.assertTrue(result["ok"])
        self.assertEqual(50, result["credit"])
        self.assertEqual(850, result["quota_remaining"])
        self.assertEqual(
            ["GET", "GET", "POST", "GET", "GET"],
            [
                call[0]
                for call in factory.sessions[0].calls
                if not call[1].endswith(dumate_daily.USER_INFO_PATH)
            ],
        )
        post_headers = next(
            call[2]["headers"]
            for call in factory.sessions[0].calls
            if call[0] == "POST"
        )
        self.assertEqual("csrf-secret", post_headers["csrftoken"])
        self.assertEqual(
            "XMLHttpRequest",
            post_headers["X-Requested-With"],
        )
        self.assertEqual("https://example.test", post_headers["Origin"])

    def test_rotated_session_cookie_is_captured(self):
        rotated = bonus(True, 13000)
        rotated.cookies = {"bce-sessionid": "session-new"}
        factory = SessionFactory([[rotated, quota(17970, 100)]])
        result = dumate_daily.check_account(
            account(),
            mode="claim",
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("ALREADY_CLAIMED", result["result"])
        self.assertTrue(result.get("cookie_rotated"))
        self.assertIn("bce-sessionid=session-new", result["new_cookie"])
        self.assertIn("bce-user-info=csrf-secret", result["new_cookie"])

    def test_already_claimed_skips_post(self):
        factory = SessionFactory(
            [[bonus(True, 900, 30), quota(2000, 500)]]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("ALREADY_CLAIMED", result["result"])
        self.assertTrue(result["ok"])
        self.assertEqual(
            ["GET", "GET"],
            [
                call[0]
                for call in factory.sessions[0].calls
                if not call[1].endswith(dumate_daily.USER_INFO_PATH)
            ],
        )

    def test_query_mode_does_not_claim(self):
        factory = SessionFactory(
            [[bonus(False, 100, 2), quota(500, 100)]]
        )
        result = dumate_daily.check_account(
            account(),
            mode="query",
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("AVAILABLE", result["result"])
        self.assertFalse(result["claimed"])
        self.assertEqual(
            ["GET", "GET"],
            [
                call[0]
                for call in factory.sessions[0].calls
                if not call[1].endswith(dumate_daily.USER_INFO_PATH)
            ],
        )

    def test_post_success_without_points_delta_is_not_success(self):
        factory = SessionFactory(
            [
                [
                    bonus(False, 100, 2),
                    quota(500, 100),
                    api(True),
                    bonus(True, 100, 3),
                    quota(500, 100),
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("CREDIT_UNCONFIRMED", result["result"])
        self.assertFalse(result["ok"])
        self.assertIsNone(result["credit"])

    def test_post_success_but_still_unissued_is_failure(self):
        factory = SessionFactory(
            [
                [
                    bonus(False, 100, 2),
                    quota(500, 100),
                    api(True),
                    bonus(False, 100, 2),
                    quota(500, 100),
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("CLAIM_NOT_APPLIED", result["result"])
        self.assertFalse(result["ok"])

    def test_html_login_page_is_auth_expired(self):
        factory = SessionFactory(
            [
                [
                    FakeResponse(
                        status_code=200,
                        text="<!DOCTYPE html><html>请登录</html>",
                        headers={"Content-Type": "text/html"},
                    )
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("AUTH_EXPIRED", result["result"])
        self.assertFalse(result["ok"])

    def test_redirect_to_login_is_auth_expired(self):
        factory = SessionFactory(
            [
                [
                    FakeResponse(
                        status_code=302,
                        text="",
                        headers={"Location": "https://login.bce.baidu.com/"},
                    )
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("AUTH_EXPIRED", result["result"])

    def test_missing_csrf_blocks_claim(self):
        missing = dumate_daily.load_accounts(
            {"DUMATE_COOKIE": "bce-sessionid=session-only"}
        )[0]
        factory = SessionFactory([])
        result = dumate_daily.check_account(
            missing,
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("CREDENTIAL_INCOMPLETE", result["result"])
        self.assertEqual([], factory.sessions)

    def test_api_error_redacts_cookie_values(self):
        factory = SessionFactory(
            [
                [
                    FakeResponse(
                        {
                            "code": 500,
                            "success": False,
                            "message": "rejected session-secret and csrf-secret",
                        }
                    )
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        rendered = json.dumps(result, ensure_ascii=False)
        self.assertEqual("BUSINESS_ERROR", result["result"])
        self.assertNotIn("session-secret", rendered)
        self.assertNotIn("csrf-secret", rendered)
        self.assertIn("[REDACTED]", rendered)

    def test_version_gate_message_is_version_too_old(self):
        factory = SessionFactory(
            [
                [
                    FakeResponse(
                        {
                            "code": 4001,
                            "success": False,
                            "message": "您当前版本无法参加此活动，请更新成最新版本",
                        }
                    )
                    for _ in range(dumate_daily.MAX_VERSION_BUMPS + 1)
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
            _autodetected=True,
        )
        self.assertEqual("VERSION_TOO_OLD", result["result"])
        self.assertFalse(result["ok"])
        self.assertIn("DUMATE_APP_VERSION", result["message"])
        self.assertIn("自动跟随官方更新页", result["message"])
        self.assertNotIn("session-secret", result["message"])

    def test_version_gate_auto_bumps_until_accepted(self):
        factory = SessionFactory(
            [
                [
                    FakeResponse(
                        {
                            "code": 4001,
                            "success": False,
                            "message": "您当前版本无法参加此活动，请更新成最新版本",
                        }
                    ),
                    bonus(True, 100),
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertTrue(result["ok"])
        versions = [
            call[2]["headers"]["dumate-version"]
            for call in factory.sessions[0].calls
        ]
        major, minor, patch = dumate_daily._version_tuple(dumate_daily.DEFAULT_APP_VERSION)
        next_version = "%d.%d.%d" % (major, minor, patch + 1)
        self.assertIn(dumate_daily.DEFAULT_APP_VERSION, versions)
        self.assertIn(next_version, versions)
        self.assertEqual(next_version, dumate_daily.APP_VERSION)

    def test_headers_include_stable_device_id(self):
        acc = account()
        h1 = dumate_daily._headers(acc, base_url="https://console.bce.baidu.com", post=False)
        h2 = dumate_daily._headers(acc, base_url="https://console.bce.baidu.com", post=True)
        self.assertTrue(h1["X-Dumate-Device-Id"].startswith("1|windows."))
        self.assertEqual(h1["X-Dumate-Device-Id"], h2["X-Dumate-Device-Id"])
        self.assertNotIn("session-secret", h1["X-Dumate-Device-Id"])

    def test_business_error_stays_business_error(self):
        factory = SessionFactory(
            [
                [
                    FakeResponse(
                        {
                            "code": 5001,
                            "success": False,
                            "message": "活动太火爆了",
                        }
                    )
                ]
            ]
        )
        result = dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertEqual("BUSINESS_ERROR", result["result"])

    def test_client_fingerprint_headers_are_sent(self):
        factory = SessionFactory(
            [
                [
                    bonus(True, 1000),
                    quota(22260, 19954.9),
                    bonus(True, 1000),
                ]
            ]
        )
        dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        self.assertTrue(factory.sessions)
        sent = factory.sessions[0].calls
        self.assertTrue(sent)
        for method, url, kwargs in sent:
            headers = kwargs.get("headers") or {}
            self.assertEqual(dumate_daily.APP_VERSION, headers["dumate-version"])
            self.assertEqual("desktop", headers["X-Dumate-Client-Type"])
            self.assertEqual(dumate_daily.DUMATE_CHANNEL, headers["X-Dumate-Channel"])
            self.assertIn("qianfan-desktop-app/" + dumate_daily.APP_VERSION, headers["User-Agent"])
            self.assertEqual("XMLHttpRequest", headers["X-Requested-With"])
            self.assertTrue(headers["X-Dumate-Device-Id"].startswith("1|windows."))

    def test_parse_latest_app_version_from_changelog_html(self):
        html = (
            '<h2 id="v1099">v1.0.99（2026-11-29 上线）</h2>'
            '<h2 id="v10100">v1.0.100（2026-12-01 上线）</h2>'
            '<h2 id="v10103">v1.0.103（2026-12-19 上线）</h2>'
        )
        self.assertEqual("1.0.103", dumate_daily.parse_latest_app_version(html))
        self.assertIsNone(dumate_daily.parse_latest_app_version("<html>no versions</html>"))

    def test_resolve_app_version_prefers_pinned_env_without_network(self):
        version = dumate_daily.resolve_app_version({"DUMATE_APP_VERSION": "9.9.9"})
        self.assertEqual("9.9.9", version)

    def test_resolve_app_version_falls_back_when_changelog_unreachable(self):
        version = dumate_daily.resolve_app_version(
            {"DUMATE_APP_CHANGELOG_URL": "https://127.0.0.1:9/unreachable"}
        )
        self.assertEqual(dumate_daily.DEFAULT_APP_VERSION, version)

    def test_autodetect_profile_applies_and_saves(self):
        gate = FakeResponse(
            {
                "code": 410105,
                "success": False,
                "message": "您当前版本无法参加此活动，请更新成最新版本",
            }
        )
        ok = api({"hasIssued": False, "totalPoints": "100"})
        session = FakeSession([gate, ok])
        factory = lambda: session
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".dumate-profile.json"
            orig = dumate_daily.PROFILE_PATH
            dumate_daily.PROFILE_PATH = path
            try:
                profile = dumate_daily.autodetect_profile(account(), session_factory=factory)
                saved = path.read_text(encoding="utf-8")
            finally:
                dumate_daily.PROFILE_PATH = orig
        self.assertIsNotNone(profile)
        self.assertEqual(
            (profile["base_url"], profile["app"], profile["version"]),
            dumate_daily.PROFILE_CANDIDATES[1],
        )
        self.assertEqual(profile["version"], dumate_daily.APP_VERSION)
        self.assertEqual(profile["base_url"], dumate_daily.resolve_base_url({}))
        self.assertIn(profile["version"], saved)

    def test_check_account_autodetects_after_410105(self):
        gate = FakeResponse(
            {
                "code": 410105,
                "success": False,
                "message": "您当前版本无法参加此活动，请更新成最新版本",
            }
        )
        factory = SessionFactory(
            [
                [gate] * (dumate_daily.MAX_VERSION_BUMPS + 1),
                [api({"hasIssued": False, "totalPoints": "100"})],
                [bonus(True, 100), quota(100, 20), bonus(True, 100)],
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".dumate-profile.json"
            orig = dumate_daily.PROFILE_PATH
            dumate_daily.PROFILE_PATH = path
            try:
                result = dumate_daily.check_account(
                    account(),
                    base_url="https://example.test",
                    session_factory=factory,
                )
                self.assertTrue(path.is_file())
            finally:
                dumate_daily.PROFILE_PATH = orig
        self.assertTrue(result["ok"])
        self.assertEqual("ALREADY_CLAIMED", result["result"])

    def test_multi_account_isolation_and_summary(self):
        accounts = dumate_daily.load_accounts(
            {
                "DUMATE_COOKIES": (
                    "first|bce-sessionid=a; bce-user-info=x\n"
                    "second|bce-sessionid=b; bce-user-info=y"
                )
            }
        )
        factory = SessionFactory(
            [
                [bonus(True, 10, 1), quota(100, 20)],
                [
                    FakeResponse(
                        status_code=401,
                        payload={"message": "expired"},
                    )
                ],
            ]
        )
        output = []
        results = dumate_daily.run_accounts(
            accounts,
            base_url="https://example.test",
            session_factory=factory,
            output=output.append,
        )
        self.assertEqual("ALREADY_CLAIMED", results[0]["result"])
        self.assertEqual("AUTH_EXPIRED", results[1]["result"])
        self.assertIsNot(factory.sessions[0], factory.sessions[1])
        self.assertTrue(all(session.closed for session in factory.sessions))
        summary = dumate_daily.build_summary(results)
        self.assertEqual(1, summary["success"])
        self.assertEqual(1, summary["failed"])
        self.assertEqual(1, summary["already_claimed"])
        self.assertNotIn("session-secret", json.dumps(output))

    def test_main_summary_is_last_and_config_error_returns_two(self):
        factory = SessionFactory(
            [[bonus(True, 10, 1), quota(100, 20)]]
        )
        output = []
        code = dumate_daily.main(
            ["--no-notify"],
            env={"DUMATE_COOKIE": COOKIE},
            session_factory=factory,
            output=output.append,
        )
        self.assertEqual(0, code)
        self.assertEqual("dumate", output[-1]["provider"])
        self.assertEqual(1, output[-1]["success"])

        config_output = []
        code = dumate_daily.main(
            [],
            env={},
            session_factory=SessionFactory([]),
            output=config_output.append,
        )
        self.assertEqual(2, code)
        self.assertEqual("CONFIG_ERROR", config_output[0]["result"])
        self.assertEqual("dumate", config_output[-1]["provider"])

    def test_main_only_filters_one_account(self):
        accounts_env = {
            "DUMATE_COOKIES": (
                "first|bce-sessionid=a; bce-user-info=x\n"
                "second|bce-sessionid=b; bce-user-info=y"
            )
        }
        factory = SessionFactory(
            [[bonus(True, 10, 1), quota(100, 20)]]
        )
        output = []
        with contextlib.redirect_stdout(io.StringIO()):
            code = dumate_daily.main(
                ["--only", "2", "--no-notify"],
                env=accounts_env,
                session_factory=factory,
                output=output.append,
            )
        self.assertEqual(0, code)
        self.assertEqual(1, output[-1]["accounts"])
        self.assertEqual("second", output[0]["account"])

    def test_user_info_called_first_to_trigger_daily_login_grant(self):
        factory = SessionFactory([[bonus(True, 10, 1), quota(100, 20)]])
        dumate_daily.check_account(
            account(),
            base_url="https://example.test",
            session_factory=factory,
        )
        calls = factory.sessions[0].calls
        self.assertEqual("GET", calls[0][0])
        self.assertTrue(calls[0][1].endswith(dumate_daily.USER_INFO_PATH))


if __name__ == "__main__":
    unittest.main()
