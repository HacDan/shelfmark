"""Tests for the interactive captcha relay manager, channels and interaction scope."""

from __future__ import annotations

from pathlib import Path

from shelfmark.api import websocket as websocket_module
from shelfmark.bypass import captcha_relay
from shelfmark.bypass.captcha_relay import (
    CAPTCHA_CHALLENGE_EVENT,
    CAPTCHA_CLOSED_EVENT,
    CaptchaRelayManager,
    ClientWait,
    FileChallengeChannel,
    FileRelayParent,
    InteractionContext,
    LocalChallengeChannel,
    current_interaction,
    use_interaction,
    use_interaction_context,
)


def _capture_emits(monkeypatch):
    emitted: list[tuple[str, dict, int | None]] = []
    monkeypatch.setattr(
        websocket_module.ws_manager,
        "emit_to_owner_and_admins",
        lambda event, payload, user_id: emitted.append((event, payload, user_id)),
    )
    return emitted


def _open(
    manager: CaptchaRelayManager, challenge_id: str, *, owner: int | None = 7, ttl: float = 60.0
):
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


def test_open_update_and_close_emit_to_the_owner(monkeypatch):
    manager = CaptchaRelayManager()
    emitted = _capture_emits(monkeypatch)

    _open(manager, "c1", owner=7)

    event, payload, user_id = emitted[-1]
    assert event == CAPTCHA_CHALLENGE_EVENT
    assert user_id == 7
    assert payload["id"] == "c1"
    assert payload["host"] == "welib.gl"
    assert payload["image"] == "data:image/png;base64,AAA"
    assert payload["revision"] == 1
    assert payload["expires_in"] > 0

    manager.update_challenge("c1", "data:image/png;base64,BBB")

    event, payload, user_id = emitted[-1]
    assert (event, user_id, payload["revision"]) == (CAPTCHA_CHALLENGE_EVENT, 7, 2)
    assert payload["image"] == "data:image/png;base64,BBB"

    manager.close_challenge("c1", "solved")

    assert emitted[-1] == (CAPTCHA_CLOSED_EVENT, {"id": "c1", "reason": "solved"}, 7)
    assert manager.pending_for(actor_user_id=7, is_admin=False) == []


def test_clicks_and_cancel_are_scoped_to_the_owner(monkeypatch):
    _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    commands = _open(manager, "c1", owner=7)

    assert manager.submit_click("c1", 0.25, 0.5, actor_user_id=8, is_admin=False) == "forbidden"
    assert commands == []
    assert (
        manager.submit_click("missing", 0.25, 0.5, actor_user_id=7, is_admin=False) == "not_found"
    )

    assert manager.submit_click("c1", 0.25, 0.5, actor_user_id=7, is_admin=False) == "ok"
    assert manager.submit_click("c1", 0.1, 0.2, actor_user_id=None, is_admin=True) == "ok"
    assert commands == [
        {"type": "click", "x": 0.25, "y": 0.5},
        {"type": "click", "x": 0.1, "y": 0.2},
    ]

    assert (
        manager.submit_drag("c1", 0.1, 0.2, 0.8, 0.9, actor_user_id=8, is_admin=False)
        == "forbidden"
    )
    assert manager.submit_drag("c1", 0.1, 0.2, 0.8, 0.9, actor_user_id=7, is_admin=False) == "ok"
    assert commands[-1] == {
        "type": "drag",
        "start_x": 0.1,
        "start_y": 0.2,
        "end_x": 0.8,
        "end_y": 0.9,
    }

    assert manager.cancel_challenge("c1", actor_user_id=8, is_admin=False) == "forbidden"
    assert manager.cancel_challenge("c1", actor_user_id=7, is_admin=False) == "ok"
    assert commands[-1] == {"type": "cancel"}
    assert manager.cancel_challenge("c1", actor_user_id=7, is_admin=False) == "not_found"


def test_pending_for_filters_by_owner_and_expiry(monkeypatch):
    _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    _open(manager, "mine", owner=7)
    _open(manager, "other", owner=8)
    _open(manager, "old", owner=7, ttl=-1)

    assert [c["id"] for c in manager.pending_for(actor_user_id=7, is_admin=False)] == ["mine"]
    assert {c["id"] for c in manager.pending_for(actor_user_id=None, is_admin=True)} == {
        "mine",
        "other",
    }


def _closed_events(emitted):
    return [payload for event, payload, _user in emitted if event == CAPTCHA_CLOSED_EVENT]


def test_expired_challenges_treat_clicks_and_cancel_as_not_found(monkeypatch):
    emitted = _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    clock = {"now": 1000.0}
    monkeypatch.setattr(captcha_relay.time, "time", lambda: clock["now"])

    click_commands = _open(manager, "clicked", owner=7, ttl=10.0)
    clock["now"] = 1020.0
    emitted.clear()
    assert manager.submit_click("clicked", 0.5, 0.5, actor_user_id=7, is_admin=False) == (
        "not_found"
    )
    assert click_commands == []
    assert _closed_events(emitted) == [{"id": "clicked", "reason": "expired"}]
    manager.close_challenge("clicked", "timeout")
    assert _closed_events(emitted) == [{"id": "clicked", "reason": "expired"}]

    cancel_commands = _open(manager, "cancelled", owner=7, ttl=10.0)
    clock["now"] = 1040.0
    emitted.clear()
    assert manager.cancel_challenge("cancelled", actor_user_id=7, is_admin=False) == "not_found"
    assert cancel_commands == []
    assert _closed_events(emitted) == [{"id": "cancelled", "reason": "expired"}]
    manager.close_challenge("cancelled", "timeout")
    assert _closed_events(emitted) == [{"id": "cancelled", "reason": "expired"}]


def test_open_update_and_pending_prune_expired_challenges(monkeypatch):
    emitted = _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    clock = {"now": 1000.0}
    monkeypatch.setattr(captcha_relay.time, "time", lambda: clock["now"])

    _open(manager, "old-open", owner=7, ttl=10.0)
    clock["now"] = 1020.0
    emitted.clear()
    _open(manager, "fresh", owner=7, ttl=100.0)
    assert _closed_events(emitted) == [{"id": "old-open", "reason": "expired"}]
    manager.close_challenge("old-open", "timeout")
    assert _closed_events(emitted) == [{"id": "old-open", "reason": "expired"}]

    _open(manager, "old-update", owner=7, ttl=10.0)
    clock["now"] = 1040.0
    emitted.clear()
    manager.update_challenge("old-update", "late-image")
    assert [event for event, _payload, _user in emitted if event == CAPTCHA_CHALLENGE_EVENT] == []
    assert _closed_events(emitted) == [{"id": "old-update", "reason": "expired"}]
    manager.close_challenge("old-update", "timeout")
    assert _closed_events(emitted) == [{"id": "old-update", "reason": "expired"}]

    _open(manager, "old-pending", owner=7, ttl=10.0)
    clock["now"] = 1060.0
    emitted.clear()
    assert [item["id"] for item in manager.pending_for(actor_user_id=None, is_admin=True)] == [
        "fresh"
    ]
    assert _closed_events(emitted) == [{"id": "old-pending", "reason": "expired"}]


def test_interaction_context_managers_set_and_reset_scope():
    assert current_interaction() is None

    with use_interaction(user_id=42):
        assert current_interaction() == InteractionContext(user_id=42, enabled=True)
        file_context = InteractionContext(
            user_id=3, enabled=True, file_relay_dir=Path("/tmp/relay")
        )
        with use_interaction_context(file_context):
            assert current_interaction() == file_context
        assert current_interaction() == InteractionContext(user_id=42, enabled=True)

    assert current_interaction() is None


def test_local_channel_round_trip(monkeypatch):
    emitted = _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    monkeypatch.setattr(captcha_relay, "manager", manager)
    channel = LocalChallengeChannel(owner_user_id=7, timeout_seconds=30)

    channel.open(host="welib.gl", image="image-1")

    assert (
        manager.submit_click(channel.challenge_id, 0.4, 0.6, actor_user_id=7, is_admin=False)
        == "ok"
    )
    assert channel.poll_command() == {"type": "click", "x": 0.4, "y": 0.6}
    assert (
        manager.submit_drag(
            channel.challenge_id, 0.1, 0.2, 0.8, 0.9, actor_user_id=7, is_admin=False
        )
        == "ok"
    )
    assert channel.poll_command() == {
        "type": "drag",
        "start_x": 0.1,
        "start_y": 0.2,
        "end_x": 0.8,
        "end_y": 0.9,
    }
    assert channel.poll_command() is None

    channel.update("image-2")
    assert emitted[-1][1]["image"] == "image-2"

    channel.close("solved")
    channel.close("solved")
    assert [item for item, _payload, _user in emitted if item == CAPTCHA_CLOSED_EVENT] == [
        CAPTCHA_CLOSED_EVENT
    ]
    assert manager.pending_for(actor_user_id=7, is_admin=False) == []


def test_file_channel_and_parent_round_trip(tmp_path, monkeypatch):
    emitted = _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    manager.has_clients = lambda _owner: True
    monkeypatch.setattr(captcha_relay, "manager", manager)
    relay_dir = tmp_path / "relay"
    channel = FileChallengeChannel(relay_dir, timeout_seconds=30)
    parent = FileRelayParent(relay_dir, owner_user_id=7)

    channel.open(host="welib.gl", image="image-1")
    parent.poll_once()

    opened = [payload for event, payload, _user in emitted if event == CAPTCHA_CHALLENGE_EVENT]
    assert [payload["id"] for payload in opened] == [channel.challenge_id]
    assert opened[0]["host"] == "welib.gl"

    assert (
        manager.submit_click(channel.challenge_id, 0.4, 0.6, actor_user_id=7, is_admin=False)
        == "ok"
    )
    assert channel.poll_command() == {"type": "click", "x": 0.4, "y": 0.6}

    channel.update("image-2")
    parent.poll_once()
    assert emitted[-1][0] == CAPTCHA_CHALLENGE_EVENT
    assert emitted[-1][1]["revision"] == 2

    channel.close("solved")
    parent.poll_once()
    assert emitted[-1][0] == CAPTCHA_CLOSED_EVENT
    assert emitted[-1][1] == {"id": channel.challenge_id, "reason": "solved"}


def test_file_parent_aborts_challenge_when_no_window_can_see_it(tmp_path, monkeypatch):
    emitted = _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    manager.has_clients = lambda _owner: False
    monkeypatch.setattr(captcha_relay, "manager", manager)
    monkeypatch.setattr(captcha_relay, "CAPTCHA_CLIENT_WAIT_SECONDS", 0.0)
    relay_dir = tmp_path / "relay"
    channel = FileChallengeChannel(relay_dir, timeout_seconds=30)
    parent = FileRelayParent(relay_dir, owner_user_id=7)

    channel.open(host="welib.gl", image="image-1")
    parent.poll_once()
    # The first tick starts the no-window grace period.
    assert channel.poll_command() is None

    parent.poll_once()
    command = channel.poll_command()
    assert command is not None
    assert command["type"] == "abort"
    assert "no Shelfmark window" in command["message"]
    assert any(
        event == CAPTCHA_CLOSED_EVENT and payload["reason"] == "unavailable"
        for event, payload, _user in emitted
    )
    assert manager.pending_for(actor_user_id=7, is_admin=False) == []

    parent.poll_once()
    assert channel.poll_command() is None


def test_file_parent_keeps_challenge_while_a_window_is_connected(tmp_path, monkeypatch):
    _capture_emits(monkeypatch)
    manager = CaptchaRelayManager()
    manager.has_clients = lambda _owner: True
    monkeypatch.setattr(captcha_relay, "manager", manager)
    relay_dir = tmp_path / "relay"
    channel = FileChallengeChannel(relay_dir, timeout_seconds=30)
    parent = FileRelayParent(relay_dir, owner_user_id=7)

    channel.open(host="welib.gl", image="image-1")
    parent.poll_once()

    assert channel.poll_command() is None
    assert [c["id"] for c in manager.pending_for(actor_user_id=7, is_admin=False)] == [
        channel.challenge_id
    ]


def test_client_wait_resets_when_a_window_reconnects():
    connected = {"value": True}
    wait = ClientWait(lambda: connected["value"], grace_seconds=0.0)
    assert wait.expired() is False
    connected["value"] = False
    assert wait.expired() is False
    connected["value"] = True
    assert wait.expired() is False
    connected["value"] = False
    assert wait.expired() is False
    assert wait.expired() is True


def test_has_clients_follows_socket_io_and_owner_connections(monkeypatch):
    manager = CaptchaRelayManager()
    monkeypatch.setattr(websocket_module.ws_manager, "is_enabled", lambda: False)
    assert manager.has_clients(None) is False

    monkeypatch.setattr(websocket_module.ws_manager, "is_enabled", lambda: True)
    counts = {None: 1, 7: 2, 8: 0}
    monkeypatch.setattr(
        websocket_module.ws_manager, "client_count_for_user", lambda user_id: counts[user_id]
    )
    assert manager.has_clients(None) is True
    assert manager.has_clients(7) is True
    assert manager.has_clients(8) is False
