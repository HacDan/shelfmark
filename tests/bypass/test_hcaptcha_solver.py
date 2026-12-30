"""Tests for the optional external hCaptcha token solver."""

import asyncio
import json
from threading import Event
from types import SimpleNamespace

import pytest
import requests

from shelfmark.bypass import hcaptcha_solver, internal_bypasser


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self._responses:
            raise AssertionError(f"unexpected solver request: {method} {url}")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _configure(monkeypatch, *, api_key="solver-key"):
    values = {"HCAPTCHA_SOLVER_API_KEY": api_key}

    def fake_get(key, default=None, user_id=None):
        del user_id
        return values.get(key, default)

    monkeypatch.setattr(hcaptcha_solver.config, "get", fake_get)
    return values


def test_solver_is_disabled_without_an_api_key(monkeypatch):
    _configure(monkeypatch, api_key="")
    monkeypatch.setattr(
        hcaptcha_solver.network,
        "get_public_session",
        lambda: pytest.fail("solver session opened without an API key"),
    )

    assert hcaptcha_solver.solver_configured() is False
    assert hcaptcha_solver.solve_hcaptcha("https://welib.gl/verify_captcha", "site-key") is None


def test_ninetile_solve_times_out_and_cancels_by_30_seconds(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(
        [
            FakeResponse(202, {"id": "solve_123", "status": "pending"}),
            FakeResponse(200, {"id": "solve_123", "status": "pending"}),
            FakeResponse(200, {}),
        ]
    )
    monkeypatch.setattr(hcaptcha_solver.network, "get_public_session", lambda: session)
    monkeypatch.setattr(hcaptcha_solver, "_wait", lambda _seconds, _cancel: False)
    times = iter([0.0, 0.0, 30.1])
    monkeypatch.setattr(hcaptcha_solver.time, "monotonic", lambda: next(times))

    assert hcaptcha_solver.solve_hcaptcha("https://welib.gl/verify_captcha", "site-key") is None
    assert session.calls[-1][0] == "DELETE"
    assert session.calls[-1][1] == "https://api.ninetile.io/v1/solves/solve_123"


def test_ninetile_solves_after_polling_and_returns_token_and_user_agent(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(
        [
            FakeResponse(202, {"id": "solve_123", "status": "pending"}),
            FakeResponse(202, {"id": "solve_123", "status": "solving"}),
            FakeResponse(
                200,
                {
                    "id": "solve_123",
                    "status": "solved",
                    "token": "ninetile-token",
                    "user_agent": "Ninetile-UA",
                },
            ),
        ]
    )
    monkeypatch.setattr(hcaptcha_solver.network, "get_public_session", lambda: session)
    monkeypatch.setattr(hcaptcha_solver, "_wait", lambda _seconds, _cancel: False)

    result = hcaptcha_solver.solve_hcaptcha(
        "https://welib.gl/verify_captcha",
        "site-key",
    )

    assert result == hcaptcha_solver.SolvedHcaptcha("ninetile-token", "Ninetile-UA")
    assert [(method, url) for method, url, _ in session.calls] == [
        ("POST", "https://api.ninetile.io/v1/solves"),
        ("GET", "https://api.ninetile.io/v1/solves/solve_123"),
        ("GET", "https://api.ninetile.io/v1/solves/solve_123"),
    ]
    create_kwargs = session.calls[0][2]
    assert create_kwargs["headers"]["Authorization"] == "Bearer solver-key"
    assert create_kwargs["json"] == {
        "type": "hcaptcha",
        "sitekey": "site-key",
        "url": "https://welib.gl/verify_captcha",
    }
    assert "solver-key" not in session.calls[0][1]


def test_ninetile_poll_failure_cancels_the_remote_solve(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(
        [
            FakeResponse(202, {"id": "solve_123", "status": "pending"}),
            FakeResponse(500, {"error": "server error"}),
            FakeResponse(200, {}),
        ]
    )
    monkeypatch.setattr(hcaptcha_solver.network, "get_public_session", lambda: session)
    monkeypatch.setattr(hcaptcha_solver, "_wait", lambda _seconds, _cancel: False)

    assert hcaptcha_solver.solve_hcaptcha("https://welib.gl/verify_captcha", "site-key") is None
    assert session.calls[-1][0] == "DELETE"
    assert session.calls[-1][1] == "https://api.ninetile.io/v1/solves/solve_123"


def test_ninetile_failed_solve_returns_none(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(
        [
            FakeResponse(202, {"id": "solve_123", "status": "pending"}),
            FakeResponse(
                200,
                {
                    "id": "solve_123",
                    "status": "failed",
                    "error": {"code": "challenge_failed", "message": "no solution"},
                },
            ),
        ]
    )
    monkeypatch.setattr(hcaptcha_solver.network, "get_public_session", lambda: session)
    monkeypatch.setattr(hcaptcha_solver, "_wait", lambda _seconds, _cancel: False)

    assert hcaptcha_solver.solve_hcaptcha("https://welib.gl/verify_captcha", "site-key") is None


def test_ninetile_cancellation_cancels_the_remote_solve(monkeypatch):
    _configure(monkeypatch)
    cancel_flag = Event()
    session = FakeSession(
        [
            FakeResponse(202, {"id": "solve_123", "status": "pending"}),
            FakeResponse(200, {}),
        ]
    )
    monkeypatch.setattr(hcaptcha_solver.network, "get_public_session", lambda: session)

    def cancel_wait(_seconds, _cancel_flag):
        cancel_flag.set()
        return True

    monkeypatch.setattr(hcaptcha_solver, "_wait", cancel_wait)

    assert (
        hcaptcha_solver.solve_hcaptcha(
            "https://welib.gl/verify_captcha",
            "site-key",
            cancel_flag=cancel_flag,
        )
        is None
    )
    assert session.calls[-1][0] == "DELETE"
    assert session.calls[-1][1] == "https://api.ninetile.io/v1/solves/solve_123"


def test_solver_request_error_redacts_the_api_key(monkeypatch):
    _configure(monkeypatch)
    warnings = []
    monkeypatch.setattr(
        hcaptcha_solver.logger,
        "warning",
        lambda template, *args: warnings.append(template % args if args else template),
    )

    class FailingSession:
        def request(self, method, url, **kwargs):
            del method, kwargs
            raise requests.exceptions.ConnectionError(
                f"failed https://api.ninetile.io/v1/solves?key=solver-key ({url})"
            )

    monkeypatch.setattr(hcaptcha_solver.network, "get_public_session", lambda: FailingSession())

    assert hcaptcha_solver.solve_hcaptcha("https://welib.gl/verify_captcha", "site-key") is None
    joined = " ".join(warnings)
    assert "solver-key" not in joined
    assert "REDACTED" in joined


def test_bypass_uses_hcaptcha_solver_before_browser_methods(monkeypatch):
    method_calls = []

    async def fake_is_bypassed(_page):
        return False

    async def fake_detect(_page):
        return "hcaptcha"

    async def fake_solve(_page, _cancel_flag):
        return True

    async def fake_method(_page):
        method_calls.append("called")
        return False

    monkeypatch.setattr(internal_bypasser, "_is_bypassed", fake_is_bypassed)
    monkeypatch.setattr(internal_bypasser, "_detect_challenge_type", fake_detect)
    monkeypatch.setattr(internal_bypasser.hcaptcha_solver, "solver_configured", lambda: True)
    monkeypatch.setattr(internal_bypasser, "_solve_hcaptcha_with_service", fake_solve)
    monkeypatch.setattr(internal_bypasser, "BYPASS_METHODS", [fake_method])

    assert (
        asyncio.run(
            internal_bypasser._bypass(SimpleNamespace(), max_retries=1, allow_hcaptcha_solver=True)
        )
        is True
    )
    assert method_calls == []


def test_bypass_continues_with_browser_methods_after_solver_failure(monkeypatch):
    method_calls = []

    async def fake_is_bypassed(_page):
        return False

    async def fake_detect(_page):
        return "hcaptcha"

    async def fake_solve(_page, _cancel_flag):
        return False

    async def fake_method(_page):
        method_calls.append("called")
        return True

    monkeypatch.setattr(internal_bypasser, "_is_bypassed", fake_is_bypassed)
    monkeypatch.setattr(internal_bypasser, "_detect_challenge_type", fake_detect)
    monkeypatch.setattr(internal_bypasser.hcaptcha_solver, "solver_configured", lambda: True)
    monkeypatch.setattr(internal_bypasser, "_solve_hcaptcha_with_service", fake_solve)
    monkeypatch.setattr(internal_bypasser, "BYPASS_METHODS", [fake_method])

    assert (
        asyncio.run(
            internal_bypasser._bypass(SimpleNamespace(), max_retries=1, allow_hcaptcha_solver=True)
        )
        is True
    )
    assert method_calls == ["called"]


def test_bypass_does_not_use_solver_without_weblib_scope(monkeypatch):
    method_calls = []
    solver_calls = []

    async def fake_is_bypassed(_page):
        return False

    async def fake_detect(_page):
        return "hcaptcha"

    async def fake_solve(_page, _cancel_flag):
        solver_calls.append("solver")
        return True

    async def fake_method(_page):
        method_calls.append("called")
        return True

    monkeypatch.setattr(internal_bypasser, "_is_bypassed", fake_is_bypassed)
    monkeypatch.setattr(internal_bypasser, "_detect_challenge_type", fake_detect)
    monkeypatch.setattr(internal_bypasser.hcaptcha_solver, "solver_configured", lambda: True)
    monkeypatch.setattr(internal_bypasser, "_solve_hcaptcha_with_service", fake_solve)
    monkeypatch.setattr(internal_bypasser, "BYPASS_METHODS", [fake_method])

    assert asyncio.run(internal_bypasser._bypass(SimpleNamespace(), max_retries=1)) is True
    assert solver_calls == []
    assert method_calls == ["called"]


def test_bypass_does_not_retry_solver_across_outer_attempts(monkeypatch):
    solver_calls = []

    async def fake_is_bypassed(_page):
        return False

    async def fake_detect(_page):
        return "hcaptcha"

    async def fake_solve(_page, _cancel_flag):
        solver_calls.append("solver")
        return False

    async def fake_method(_page):
        return False

    async def fake_challenge_visible(_page):
        return False

    monkeypatch.setattr(internal_bypasser, "_is_bypassed", fake_is_bypassed)
    monkeypatch.setattr(internal_bypasser, "_detect_challenge_type", fake_detect)
    monkeypatch.setattr(
        internal_bypasser, "_has_visible_hcaptcha_challenge", fake_challenge_visible
    )
    monkeypatch.setattr(internal_bypasser.hcaptcha_solver, "solver_configured", lambda: True)
    monkeypatch.setattr(internal_bypasser, "_solve_hcaptcha_with_service", fake_solve)
    monkeypatch.setattr(internal_bypasser, "BYPASS_METHODS", [fake_method])
    state: dict[str, bool] = {}

    assert (
        asyncio.run(
            internal_bypasser._bypass(
                SimpleNamespace(),
                max_retries=1,
                allow_hcaptcha_solver=True,
                hcaptcha_solver_state=state,
            )
        )
        is False
    )
    assert (
        asyncio.run(
            internal_bypasser._bypass(
                SimpleNamespace(),
                max_retries=1,
                allow_hcaptcha_solver=True,
                hcaptcha_solver_state=state,
            )
        )
        is False
    )
    assert solver_calls == ["solver"]


WINDOWS_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class FakeCaptchaPage:
    def __init__(self):
        self.expressions = []
        self.sent_commands = []

    async def get_current_url(self):
        return "https://welib.gl/verify_captcha"

    async def evaluate(self, expression):
        self.expressions.append(expression)
        if expression == internal_bypasser._HCAPTCHA_SITEKEY_JS:
            return "site-key"
        if "const token =" in expression:
            return True
        return ""

    async def send(self, command):
        self.sent_commands.append(command)


def test_hcaptcha_solver_path_extracts_sitekey_submits_token_and_sets_user_agent(monkeypatch):
    page = FakeCaptchaPage()
    wait_calls = []

    def fake_solve_hcaptcha(url, sitekey, *, cancel_flag=None):
        wait_calls.append(("solver", url, sitekey, cancel_flag))
        return hcaptcha_solver.SolvedHcaptcha("solver-token", WINDOWS_CHROME_UA)

    async def fake_wait(_page, **_kwargs):
        wait_calls.append(("wait",))
        return True

    monkeypatch.setattr(hcaptcha_solver, "solver_configured", lambda: True)
    monkeypatch.setattr(hcaptcha_solver, "solve_hcaptcha", fake_solve_hcaptcha)
    monkeypatch.setattr(internal_bypasser, "_wait_for_hcaptcha_solve", fake_wait)

    result = asyncio.run(internal_bypasser._solve_hcaptcha_with_service(page, cancel_flag=None))

    assert result is True
    assert wait_calls[0] == (
        "solver",
        "https://welib.gl/verify_captcha",
        "site-key",
        None,
    )
    assert wait_calls[1] == ("wait",)
    token_expressions = [expr for expr in page.expressions if "solver-token" in expr]
    assert len(token_expressions) == 1
    assert "h-captcha-response" in token_expressions[0]
    assert "form.submit()" in token_expressions[0]
    assert len(page.sent_commands) == 1
    command = next(page.sent_commands[0])
    assert command["method"] == "Emulation.setUserAgentOverride"
    params = command["params"]
    assert params["userAgent"] == WINDOWS_CHROME_UA
    assert params["platform"] == "Win32"
    assert params["userAgentMetadata"]["platform"] == "Windows"
    assert params["userAgentMetadata"]["brands"] == [
        {"brand": "Google Chrome", "version": "131"},
        {"brand": "Chromium", "version": "131"},
        {"brand": "Not_A Brand", "version": "24"},
    ]


def test_hcaptcha_solver_path_restores_user_agent_when_token_is_rejected(monkeypatch):
    page = FakeCaptchaPage()

    def fake_solve_hcaptcha(_url, _sitekey, *, cancel_flag=None):
        del cancel_flag
        return hcaptcha_solver.SolvedHcaptcha("solver-token", WINDOWS_CHROME_UA)

    async def fake_wait(_page, **_kwargs):
        return False

    monkeypatch.setattr(hcaptcha_solver, "solver_configured", lambda: True)
    monkeypatch.setattr(hcaptcha_solver, "solve_hcaptcha", fake_solve_hcaptcha)
    monkeypatch.setattr(internal_bypasser, "_wait_for_hcaptcha_solve", fake_wait)

    result = asyncio.run(internal_bypasser._solve_hcaptcha_with_service(page, cancel_flag=None))

    assert result is False
    assert len(page.sent_commands) == 2
    clear_command = next(page.sent_commands[1])
    assert clear_command["params"] == {"userAgent": ""}


def test_helper_payload_and_child_forward_hcaptcha_solver_scope(monkeypatch, tmp_path):
    payloads = []

    def fake_run(payload, _timeout, _cancel_flag, relay=None):
        del relay
        payloads.append(payload)
        return {
            "ok": True,
            "html": "<html>ok</html>",
            "cookies": {},
            "user_agents": {},
            "public_mirror_hosts": [],
        }

    monkeypatch.setattr(internal_bypasser._BYPASS_HELPER, "run", fake_run)
    assert (
        internal_bypasser._get_via_subprocess(
            "https://welib.gl/search", 1, allow_hcaptcha_solver=True
        )
        == "<html>ok</html>"
    )
    assert payloads[0]["allow_hcaptcha_solver"] is True

    seen = []

    def fake_get(_url, retry=None, cancel_flag=None, *, cookies=None, allow_hcaptcha_solver=False):
        del retry, cancel_flag, cookies
        seen.append(allow_hcaptcha_solver)
        return "<html>ok</html>"

    monkeypatch.setattr(internal_bypasser, "get", fake_get)
    request = {
        "url": "https://welib.gl/search",
        "retry": 1,
        "result_path": str(tmp_path / "result.json"),
        "allow_hcaptcha_solver": True,
    }
    assert internal_bypasser._handle_child_request(json.dumps(request)) == 0
    assert seen == [True]
