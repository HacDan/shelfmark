"""Tests for the interactive captcha relay HTTP routes."""

from __future__ import annotations

import pytest
from flask import Flask

from shelfmark.api import websocket as websocket_module
from shelfmark.bypass.captcha_relay import CAPTCHA_CLOSED_EVENT, CaptchaRelayManager
from shelfmark.core import captcha_routes
from shelfmark.core.captcha_routes import register_captcha_routes


@pytest.fixture
def relay(monkeypatch):
    manager = CaptchaRelayManager()
    monkeypatch.setattr(captcha_routes, "captcha_manager", manager)
    emitted: list[tuple[str, dict, int | None]] = []
    monkeypatch.setattr(
        websocket_module.ws_manager,
        "emit_to_owner_and_admins",
        lambda event, payload, user_id: emitted.append((event, payload, user_id)),
    )
    return manager, emitted


@pytest.fixture
def client_factory(relay):
    def _make(*, actor_id: int, is_admin: bool = False):
        app = Flask(__name__)
        app.secret_key = "test-secret"
        register_captcha_routes(
            app,
            lambda view: view,
            resolve_status_scope=lambda: (is_admin, None, True),
        )
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["db_user_id"] = actor_id
        return client

    return _make


def _open(manager: CaptchaRelayManager, challenge_id: str, owner: int, *, ttl: float = 60.0):
    commands: list[dict] = []
    manager.open_challenge(
        challenge_id=challenge_id,
        owner_user_id=owner,
        host="welib.gl",
        image="data:image/png;base64,AAA",
        ttl_seconds=ttl,
        command_sink=commands.append,
    )
    return commands


def test_list_returns_only_own_challenges_and_admin_sees_all(relay, client_factory):
    manager, _emitted = relay
    _open(manager, "mine", 7)
    _open(manager, "other", 8)
    _open(manager, "expired", 7, ttl=-1)

    resp = client_factory(actor_id=7).get("/api/captcha/challenges")
    assert resp.status_code == 200
    assert [c["id"] for c in resp.get_json()["challenges"]] == ["mine"]

    resp = client_factory(actor_id=8).get("/api/captcha/challenges")
    assert [c["id"] for c in resp.get_json()["challenges"]] == ["other"]

    resp = client_factory(actor_id=99, is_admin=True).get("/api/captcha/challenges")
    assert {c["id"] for c in resp.get_json()["challenges"]} == {"mine", "other"}


def test_click_relays_valid_coordinates_to_the_owner(relay, client_factory):
    manager, _emitted = relay
    commands = _open(manager, "c1", 7)

    resp = client_factory(actor_id=7).post(
        "/api/captcha/challenges/c1/click", json={"x": 0.25, "y": 0.75}
    )

    assert resp.status_code == 202
    assert resp.get_json() == {"status": "sent"}
    assert commands == [{"type": "click", "x": 0.25, "y": 0.75}]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"x": "0.5", "y": 0.5},
        {"x": True, "y": 0.5},
        {"x": 0.5},
        {"x": 1.01, "y": 0.5},
        {"x": -0.01, "y": 0.5},
    ],
)
def test_click_rejects_invalid_coordinates(relay, client_factory, body):
    manager, _emitted = relay
    commands = _open(manager, "c1", 7)

    resp = client_factory(actor_id=7).post("/api/captcha/challenges/c1/click", json=body)

    assert resp.status_code == 400
    assert commands == []


def test_click_rejects_non_json_body(relay, client_factory):
    manager, _emitted = relay
    commands = _open(manager, "c1", 7)

    resp = client_factory(actor_id=7).post(
        "/api/captcha/challenges/c1/click", data="not json", content_type="text/plain"
    )

    assert resp.status_code == 400
    assert commands == []


def test_click_and_cancel_are_forbidden_for_other_users(relay, client_factory):
    manager, _emitted = relay
    commands = _open(manager, "c1", 7)
    other = client_factory(actor_id=8)

    assert (
        other.post("/api/captcha/challenges/c1/click", json={"x": 0.1, "y": 0.2}).status_code == 403
    )
    assert (
        other.post(
            "/api/captcha/challenges/c1/drag",
            json={"start_x": 0.1, "start_y": 0.2, "end_x": 0.8, "end_y": 0.9},
        ).status_code
        == 403
    )
    assert other.post("/api/captcha/challenges/c1/cancel").status_code == 403
    assert commands == []
    assert manager.pending_for(actor_user_id=7, is_admin=False)

    admin = client_factory(actor_id=99, is_admin=True)
    resp = admin.post("/api/captcha/challenges/c1/click", json={"x": 0.1, "y": 0.2})
    assert resp.status_code == 202
    resp = admin.post(
        "/api/captcha/challenges/c1/drag",
        json={"start_x": 0.1, "start_y": 0.2, "end_x": 0.8, "end_y": 0.9},
    )
    assert resp.status_code == 202
    assert commands == [
        {"type": "click", "x": 0.1, "y": 0.2},
        {"type": "drag", "start_x": 0.1, "start_y": 0.2, "end_x": 0.8, "end_y": 0.9},
    ]
    assert manager.pending_for(actor_user_id=7, is_admin=False)


def test_drag_relays_valid_coordinates_to_the_owner(relay, client_factory):
    manager, _emitted = relay
    commands = _open(manager, "c1", 7)

    resp = client_factory(actor_id=7).post(
        "/api/captcha/challenges/c1/drag",
        json={"start_x": 0.25, "start_y": 0.75, "end_x": 0.5, "end_y": 0.5},
    )

    assert resp.status_code == 202
    assert resp.get_json() == {"status": "sent"}
    assert commands == [
        {"type": "drag", "start_x": 0.25, "start_y": 0.75, "end_x": 0.5, "end_y": 0.5}
    ]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"start_x": 0.2, "start_y": 0.3, "end_x": 0.8},
        {"start_x": "0.2", "start_y": 0.3, "end_x": 0.8, "end_y": 0.9},
        {"start_x": True, "start_y": 0.3, "end_x": 0.8, "end_y": 0.9},
        {"start_x": -0.1, "start_y": 0.3, "end_x": 0.8, "end_y": 0.9},
        {"start_x": 0.2, "start_y": 0.3, "end_x": 1.1, "end_y": 0.9},
    ],
)
def test_drag_rejects_invalid_coordinates(relay, client_factory, body):
    manager, _emitted = relay
    commands = _open(manager, "c1", 7)

    resp = client_factory(actor_id=7).post("/api/captcha/challenges/c1/drag", json=body)

    assert resp.status_code == 400
    assert commands == []


def test_click_on_missing_challenge_returns_not_found(relay, client_factory):
    resp = client_factory(actor_id=7).post(
        "/api/captcha/challenges/missing/click", json={"x": 0.5, "y": 0.5}
    )

    assert resp.status_code == 404


def test_owner_cancel_closes_challenge_and_is_idempotent(relay, client_factory):
    manager, emitted = relay
    commands = _open(manager, "c1", 7)
    client = client_factory(actor_id=7)

    resp = client.post("/api/captcha/challenges/c1/cancel")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "cancelled"}
    assert commands == [{"type": "cancel"}]
    assert emitted[-1][0] == CAPTCHA_CLOSED_EVENT
    assert emitted[-1][1] == {"id": "c1", "reason": "cancelled"}

    again = client.post("/api/captcha/challenges/c1/cancel")
    assert again.status_code == 200
    assert again.get_json() == {"status": "closed"}
    assert commands == [{"type": "cancel"}]


def test_click_storage_failure_returns_503(relay, client_factory, monkeypatch):
    manager, _emitted = relay
    _open(manager, "c1", 7)

    def boom(*_args, **_kwargs):
        raise OSError("relay dir is gone")

    monkeypatch.setattr(manager, "submit_click", boom)

    resp = client_factory(actor_id=7).post(
        "/api/captcha/challenges/c1/click", json={"x": 0.5, "y": 0.5}
    )

    assert resp.status_code == 503
