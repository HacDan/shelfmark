"""Tests for WebSocket room scoping and SID room synchronization."""

from types import SimpleNamespace

from shelfmark.api import websocket as websocket_module
from shelfmark.api.websocket import WebSocketManager


def test_join_user_room_without_db_user_id_does_not_join_admin_room(monkeypatch):
    joined: list[tuple[str, str | None]] = []

    monkeypatch.setattr(
        websocket_module,
        "join_room",
        lambda room, sid=None: joined.append((room, sid)),
    )

    manager = WebSocketManager()
    manager.join_user_room("sid-1", is_admin=False, db_user_id=None)

    assert joined == []
    assert manager._user_rooms == {}


def test_room_helpers_accept_positional_scope_args(monkeypatch):
    joined: list[tuple[str, str | None]] = []

    monkeypatch.setattr(
        websocket_module,
        "join_room",
        lambda room, sid=None: joined.append((room, sid)),
    )

    manager = WebSocketManager()
    manager.join_user_room("sid-1", False, 7)
    manager.sync_user_room("sid-2", True, None)

    assert joined == [("user_7", "sid-1"), ("admins", "sid-2")]


def test_sync_user_room_moves_sid_between_rooms(monkeypatch):
    joined: list[tuple[str, str | None]] = []
    left: list[tuple[str, str | None]] = []

    monkeypatch.setattr(
        websocket_module,
        "join_room",
        lambda room, sid=None: joined.append((room, sid)),
    )
    monkeypatch.setattr(
        websocket_module,
        "leave_room",
        lambda room, sid=None: left.append((room, sid)),
    )

    manager = WebSocketManager()

    manager.sync_user_room("sid-1", is_admin=True, db_user_id=None)
    assert joined == [("admins", "sid-1")]
    assert left == []
    assert manager._user_rooms == {}

    manager.sync_user_room("sid-1", is_admin=False, db_user_id=42)
    assert joined[-1] == ("user_42", "sid-1")
    assert left[-1] == ("admins", "sid-1")
    assert manager._user_rooms == {"user_42": 1}

    manager.leave_user_room("sid-1")
    assert left[-1] == ("user_42", "sid-1")
    assert manager._user_rooms == {}


def test_sync_user_room_tracks_ref_counts_across_multiple_sids(monkeypatch):
    monkeypatch.setattr(websocket_module, "join_room", lambda *_, **__: None)
    monkeypatch.setattr(websocket_module, "leave_room", lambda *_, **__: None)

    manager = WebSocketManager()

    manager.sync_user_room("sid-a", is_admin=False, db_user_id=7)
    manager.sync_user_room("sid-b", is_admin=False, db_user_id=7)
    assert manager._user_rooms == {"user_7": 2}

    manager.sync_user_room("sid-a", is_admin=False, db_user_id=8)
    assert manager._user_rooms == {"user_7": 1, "user_8": 1}

    manager.leave_user_room("sid-a")
    manager.leave_user_room("sid-b")
    assert manager._user_rooms == {}


def _manager_with_clients(monkeypatch):
    monkeypatch.setattr(websocket_module, "join_room", lambda *_, **__: None)
    monkeypatch.setattr(websocket_module, "leave_room", lambda *_, **__: None)
    sent: list[tuple[str, dict, str | None]] = []
    fake_socketio = SimpleNamespace(
        emit=lambda event, payload, to=None: sent.append((event, payload, to))
    )
    manager = WebSocketManager()
    manager._enabled = True
    manager.socketio = fake_socketio
    manager.sync_user_room("sid-7a", is_admin=False, db_user_id=7)
    manager.sync_user_room("sid-7b", is_admin=False, db_user_id=7)
    manager.sync_user_room("sid-8", is_admin=False, db_user_id=8)
    manager.sync_user_room("sid-admin", is_admin=True, db_user_id=None)
    for sid, user_id in (("sid-7a", 7), ("sid-7b", 7), ("sid-8", 8), ("sid-admin", 99)):
        manager.set_sid_user(sid, user_id)
    return manager, sent


def test_emit_to_owner_and_admins_targets_owner_and_admin_connections(monkeypatch):
    manager, sent = _manager_with_clients(monkeypatch)

    manager.emit_to_owner_and_admins("captcha_challenge", {"id": "c1"}, 7)

    assert sent == [
        ("captcha_challenge", {"id": "c1"}, "sid-7a"),
        ("captcha_challenge", {"id": "c1"}, "sid-7b"),
        ("captcha_challenge", {"id": "c1"}, "sid-admin"),
    ]


def test_emit_to_owner_and_admins_does_not_duplicate_an_admin_owner(monkeypatch):
    manager, sent = _manager_with_clients(monkeypatch)

    manager.emit_to_owner_and_admins("captcha_challenge", {"id": "c1"}, 99)

    assert sent == [("captcha_challenge", {"id": "c1"}, "sid-admin")]


def test_emit_to_owner_and_admins_without_owner_targets_the_admin_room(monkeypatch):
    manager, sent = _manager_with_clients(monkeypatch)

    manager.emit_to_owner_and_admins("captcha_challenge", {"id": "c1"}, None)

    assert sent == [("captcha_challenge", {"id": "c1"}, "admins")]


def test_emit_to_owner_and_admins_falls_back_to_the_room_when_no_sid_is_tracked(monkeypatch):
    manager, sent = _manager_with_clients(monkeypatch)

    manager.emit_to_owner_and_admins("captcha_closed", {"id": "c1"}, 8)
    # sid-8 is tracked, so the event goes to the SID and the admin window.
    assert sent == [
        ("captcha_closed", {"id": "c1"}, "sid-8"),
        ("captcha_closed", {"id": "c1"}, "sid-admin"),
    ]

    sent.clear()
    manager.leave_user_room("sid-8")
    manager.sync_user_room("sid-5", is_admin=False, db_user_id=5)
    manager.emit_to_owner_and_admins("captcha_closed", {"id": "c2"}, 5)
    assert sent == [
        ("captcha_closed", {"id": "c2"}, "sid-admin"),
        ("captcha_closed", {"id": "c2"}, "user_5"),
    ]


def test_client_count_for_user_counts_own_connections_and_admin_windows(monkeypatch):
    manager, _sent = _manager_with_clients(monkeypatch)

    assert manager.client_count_for_user(7) == 3
    assert manager.client_count_for_user(8) == 2
    assert manager.client_count_for_user(99) == 1
    assert manager.client_count_for_user(None) == 1
    assert manager.client_count_for_user(1234) == 1

    manager.leave_user_room("sid-7a")
    assert manager.client_count_for_user(7) == 2
