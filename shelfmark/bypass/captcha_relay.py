"""Interactive hCaptcha relay between the headless bypasser and the Shelfmark UI.

The bypasser runs in a browser nobody can see. When hCaptcha opens its image
challenge, the bypasser sends a screenshot of the puzzle to the Shelfmark window of
the user who made the request, waits for that user's clicks, relays those clicks to
the browser, and sends the changed screenshot back. The verified session then lives
in the usual host-scoped cookie store.

Two channels carry the same events and commands:

* :class:`LocalChallengeChannel` for the in-process bypass (Docker off).
* :class:`FileChallengeChannel` in the helper subprocess, with
  :class:`FileRelayParent` in the web process pumping files to the UI.
"""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shelfmark.core.logger import setup_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logger = setup_logger(__name__)

# How long the user has to finish the image challenge before the request fails.
CAPTCHA_RELAY_TIMEOUT_SECONDS = 180.0
# How long a challenge waits for a connected UI before it fails with "no window".
CAPTCHA_CLIENT_WAIT_SECONDS = 10.0
CAPTCHA_NO_CLIENT_MESSAGE = (
    "hCaptcha opened an image challenge, but no Shelfmark window is open to solve it"
)
CAPTCHA_CHALLENGE_EVENT = "captcha_challenge"
CAPTCHA_CLOSED_EVENT = "captcha_closed"


@dataclass(frozen=True)
class InteractionContext:
    """How the bypasser should reach a person for an interactive challenge.

    ``enabled`` is off by default so background work (boot warm-up, probes, tests)
    keeps the old fail-fast behavior. ``file_relay_dir`` is set only in the helper
    subprocess, whose parent owns the browser-independent UI connection.
    """

    user_id: int | None = None
    enabled: bool = False
    file_relay_dir: Path | None = None


_CURRENT_INTERACTION: ContextVar[InteractionContext | None] = ContextVar(
    "shelfmark_bypass_interaction", default=None
)


@contextmanager
def use_interaction(*, user_id: int | None = None) -> Iterator[None]:
    """Enable the interactive captcha relay for the current thread or task."""
    token = _CURRENT_INTERACTION.set(InteractionContext(user_id=user_id, enabled=True))
    try:
        yield
    finally:
        _CURRENT_INTERACTION.reset(token)


@contextmanager
def use_interaction_context(context: InteractionContext | None) -> Iterator[None]:
    """Set an exact interaction context, used by the helper child process."""
    token = _CURRENT_INTERACTION.set(context)
    try:
        yield
    finally:
        _CURRENT_INTERACTION.reset(token)


def current_interaction() -> InteractionContext | None:
    """Return the interaction context of the calling thread or task, if any."""
    return _CURRENT_INTERACTION.get()


@dataclass
class _Challenge:
    id: str
    owner_user_id: int | None
    host: str
    image: str
    created_at: float
    expires_at: float
    revision: int
    command_sink: Callable[[dict[str, Any]], None]


class CaptchaRelayManager:
    """Tracks open challenges and routes user commands to the waiting bypasser.

    Lives in the web process: HTTP click/cancel requests and Socket.IO connections
    are in this process, while the helper subprocess only speaks files.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._challenges: dict[str, _Challenge] = {}

    def _emit(self, owner_user_id: int | None, event: str, payload: dict[str, Any]) -> None:
        try:
            from shelfmark.api.websocket import ws_manager

            ws_manager.emit_to_owner_and_admins(event, payload, owner_user_id)
        except Exception:
            logger.exception("Could not send %s to the Shelfmark UI", event)

    @staticmethod
    def _allowed(challenge: _Challenge, actor_user_id: int | None, is_admin: bool) -> bool:
        if is_admin:
            return True
        return actor_user_id is not None and challenge.owner_user_id == actor_user_id

    def _prune_expired_locked(self, now: float) -> list[_Challenge]:
        """Remove and return challenges past their expiry. Caller holds ``_lock``."""
        expired = [
            challenge for challenge in self._challenges.values() if challenge.expires_at <= now
        ]
        for challenge in expired:
            del self._challenges[challenge.id]
        return expired

    def _emit_closed(self, challenges: list[_Challenge], reason: str) -> None:
        for challenge in challenges:
            self._emit(
                challenge.owner_user_id,
                CAPTCHA_CLOSED_EVENT,
                {"id": challenge.id, "reason": reason},
            )

    @staticmethod
    def _payload(challenge: _Challenge) -> dict[str, Any]:
        return {
            "id": challenge.id,
            "host": challenge.host,
            "image": challenge.image,
            "revision": challenge.revision,
            "expires_in": max(0.0, challenge.expires_at - time.time()),
        }

    def open_challenge(
        self,
        *,
        challenge_id: str,
        owner_user_id: int | None,
        host: str,
        image: str,
        ttl_seconds: float,
        command_sink: Callable[[dict[str, Any]], None],
    ) -> None:
        now = time.time()
        challenge = _Challenge(
            id=challenge_id,
            owner_user_id=owner_user_id,
            host=host,
            image=image,
            created_at=now,
            expires_at=now + ttl_seconds,
            revision=1,
            command_sink=command_sink,
        )
        with self._lock:
            expired = self._prune_expired_locked(now)
            self._challenges[challenge_id] = challenge
        self._emit_closed(expired, "expired")
        self._emit(owner_user_id, CAPTCHA_CHALLENGE_EVENT, self._payload(challenge))
        logger.info("Captcha challenge %s opened for user %s", challenge_id, owner_user_id)

    def update_challenge(self, challenge_id: str, image: str) -> None:
        with self._lock:
            expired = self._prune_expired_locked(time.time())
            challenge = self._challenges.get(challenge_id)
            payload = None
            owner_user_id: int | None = None
            if challenge is not None:
                challenge.image = image
                challenge.revision += 1
                payload = self._payload(challenge)
                owner_user_id = challenge.owner_user_id
        self._emit_closed(expired, "expired")
        if payload is not None:
            self._emit(owner_user_id, CAPTCHA_CHALLENGE_EVENT, payload)

    def close_challenge(self, challenge_id: str, reason: str) -> None:
        with self._lock:
            challenge = self._challenges.pop(challenge_id, None)
        if challenge is None:
            return
        self._emit_closed([challenge], reason)
        logger.info("Captcha challenge %s closed (%s)", challenge_id, reason)

    def submit_click(
        self,
        challenge_id: str,
        x: float,
        y: float,
        *,
        actor_user_id: int | None,
        is_admin: bool,
    ) -> str:
        """Queue a normalized click for a challenge. Returns ok/not_found/forbidden."""
        with self._lock:
            expired = self._prune_expired_locked(time.time())
            challenge = self._challenges.get(challenge_id)
            sink = None
            if challenge is None:
                result = "not_found"
            elif not self._allowed(challenge, actor_user_id, is_admin):
                result = "forbidden"
            else:
                result = "ok"
                sink = challenge.command_sink
        self._emit_closed(expired, "expired")
        if sink is not None:
            sink({"type": "click", "x": x, "y": y})
        return result

    def submit_drag(
        self,
        challenge_id: str,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        *,
        actor_user_id: int | None,
        is_admin: bool,
    ) -> str:
        """Queue a normalized drag for a challenge. Returns ok/not_found/forbidden."""
        with self._lock:
            expired = self._prune_expired_locked(time.time())
            challenge = self._challenges.get(challenge_id)
            sink = None
            if challenge is None:
                result = "not_found"
            elif not self._allowed(challenge, actor_user_id, is_admin):
                result = "forbidden"
            else:
                result = "ok"
                sink = challenge.command_sink
        self._emit_closed(expired, "expired")
        if sink is not None:
            sink(
                {
                    "type": "drag",
                    "start_x": start_x,
                    "start_y": start_y,
                    "end_x": end_x,
                    "end_y": end_y,
                }
            )
        return result

    def cancel_challenge(
        self,
        challenge_id: str,
        *,
        actor_user_id: int | None,
        is_admin: bool,
    ) -> str:
        """Stop showing a challenge and tell the bypasser to give up."""
        with self._lock:
            expired = self._prune_expired_locked(time.time())
            challenge = self._challenges.get(challenge_id)
            sink = None
            owner_user_id: int | None = None
            if challenge is None:
                result = "not_found"
            elif not self._allowed(challenge, actor_user_id, is_admin):
                result = "forbidden"
            else:
                self._challenges.pop(challenge_id, None)
                result = "ok"
                sink = challenge.command_sink
                owner_user_id = challenge.owner_user_id
        self._emit_closed(expired, "expired")
        if sink is None:
            return result
        self._emit(owner_user_id, CAPTCHA_CLOSED_EVENT, {"id": challenge_id, "reason": "cancelled"})
        with suppress(Exception):
            sink({"type": "cancel"})
        return result

    def pending_for(self, *, actor_user_id: int | None, is_admin: bool) -> list[dict[str, Any]]:
        """Challenges that should be shown to a connection that just came online."""
        now = time.time()
        with self._lock:
            expired = self._prune_expired_locked(now)
            challenges = sorted(self._challenges.values(), key=lambda item: item.created_at)
            payloads = [
                self._payload(challenge)
                for challenge in challenges
                if self._allowed(challenge, actor_user_id, is_admin)
            ]
        self._emit_closed(expired, "expired")
        return payloads

    def has_clients(self, owner_user_id: int | None) -> bool:
        """Whether a window is connected that can show this owner's challenge.

        Admin windows can show any user's challenge, so they count as well.
        """
        try:
            from shelfmark.api.websocket import ws_manager
        except Exception:  # noqa: BLE001 - fall back to waiting instead of failing a solve.
            return True
        # The modal only listens on Socket.IO; with it off no window can show the puzzle.
        if not ws_manager.is_enabled():
            return False
        return ws_manager.client_count_for_user(owner_user_id) > 0


manager = CaptchaRelayManager()


class ClientWait:
    """Shared no-window timer for local and helper relay modes.

    The timer starts when a challenge is open and no UI window is connected, resets
    when a window reconnects, and expires after ``grace_seconds`` (or the module
    ``CAPTCHA_CLIENT_WAIT_SECONDS`` default).
    """

    def __init__(
        self,
        has_clients: Callable[[], bool],
        *,
        grace_seconds: float | None = None,
    ) -> None:
        self._has_clients = has_clients
        self._grace_seconds = grace_seconds
        self._missing_since: float | None = None
        self._expired = False

    def expired(self) -> bool:
        if self._expired:
            return True
        if self._has_clients():
            self._missing_since = None
            return False
        now = time.monotonic()
        if self._missing_since is None:
            self._missing_since = now
            return False
        grace = CAPTCHA_CLIENT_WAIT_SECONDS if self._grace_seconds is None else self._grace_seconds
        if now - self._missing_since >= grace:
            self._expired = True
        return self._expired


class LocalChallengeChannel:
    """In-process challenge channel: the bypasser and web UI share this process."""

    def __init__(
        self,
        *,
        owner_user_id: int | None,
        timeout_seconds: float = CAPTCHA_RELAY_TIMEOUT_SECONDS,
    ) -> None:
        self.challenge_id = uuid.uuid4().hex
        self._owner_user_id = owner_user_id
        self._timeout_seconds = timeout_seconds
        self._commands: queue.Queue[dict[str, Any]] = queue.Queue()
        self._closed = False

    def open(self, *, host: str, image: str) -> None:
        manager.open_challenge(
            challenge_id=self.challenge_id,
            owner_user_id=self._owner_user_id,
            host=host,
            image=image,
            ttl_seconds=self._timeout_seconds,
            command_sink=self._commands.put,
        )

    def update(self, image: str) -> None:
        manager.update_challenge(self.challenge_id, image)

    def poll_command(self) -> dict[str, Any] | None:
        try:
            return self._commands.get_nowait()
        except queue.Empty:
            return None

    def close(self, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        manager.close_challenge(self.challenge_id, reason)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    part_path = path.with_name(f"{path.name}.part")
    part_path.write_text(json.dumps(payload), encoding="utf-8")
    part_path.replace(path)


class FileChallengeChannel:
    """Helper-subprocess side of the relay: events out, commands in as files."""

    def __init__(
        self,
        relay_dir: Path,
        *,
        timeout_seconds: float = CAPTCHA_RELAY_TIMEOUT_SECONDS,
    ) -> None:
        self._dir = Path(relay_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self.challenge_id = uuid.uuid4().hex
        self._timeout_seconds = timeout_seconds
        self._event_seq = 0
        self._command_seq = 0
        self._closed = False

    def _event(self, kind: str, **data: Any) -> None:
        self._event_seq += 1
        payload = {"seq": self._event_seq, "kind": kind, "id": self.challenge_id, **data}
        _write_json_atomic(self._dir / f"event-{self._event_seq:06d}.json", payload)

    def open(self, *, host: str, image: str) -> None:
        self._event("open", host=host, image=image, ttl=self._timeout_seconds)

    def update(self, image: str) -> None:
        self._event("update", image=image)

    def poll_command(self) -> dict[str, Any] | None:
        path = self._dir / f"cmd-{self._command_seq + 1:06d}.json"
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None
        self._command_seq += 1
        with suppress(OSError):
            path.unlink()
        return payload if isinstance(payload, dict) else None

    def close(self, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(OSError):
            self._event("close", reason=reason)


class FileRelayParent:
    """Web-process side of the helper relay: pumps event files to the UI."""

    def __init__(self, relay_dir: Path, *, owner_user_id: int | None = None) -> None:
        self._dir = Path(relay_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._owner_user_id = owner_user_id
        self._event_seq = 0
        self._command_seq = 0
        self._command_lock = threading.Lock()
        self._open_ids: set[str] = set()
        self._client_wait = ClientWait(lambda: manager.has_clients(self._owner_user_id))

    def poll_once(self) -> None:
        """Process helper events and fail a challenge when no UI window is connected.

        The helper subprocess has no WebSocket manager of its own, so the parent
        decides here whether anyone can see the challenge and aborts the wait.
        """
        while True:
            path = self._dir / f"event-{self._event_seq + 1:06d}.json"
            if not path.exists():
                break
            try:
                event = json.loads(path.read_text(encoding="utf-8"))
            except OSError, ValueError:
                break
            self._event_seq += 1
            with suppress(OSError):
                path.unlink()
            if isinstance(event, dict):
                self._handle_event(event)
        self._abort_if_no_client()

    def _abort_if_no_client(self) -> None:
        if not self._open_ids or not self._client_wait.expired():
            return
        for challenge_id in list(self._open_ids):
            manager.close_challenge(challenge_id, "unavailable")
        self._open_ids.clear()
        with suppress(OSError):
            self._write_command({"type": "abort", "message": CAPTCHA_NO_CLIENT_MESSAGE})

    def _handle_event(self, event: dict[str, Any]) -> None:
        kind = event.get("kind")
        challenge_id = event.get("id")
        if not isinstance(challenge_id, str) or not challenge_id:
            return
        if kind == "open":
            image = event.get("image")
            if not isinstance(image, str) or not image:
                return
            host = event.get("host")
            ttl = event.get("ttl")
            ttl_seconds = (
                float(ttl)
                if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0
                else CAPTCHA_RELAY_TIMEOUT_SECONDS
            )
            self._open_ids.add(challenge_id)
            manager.open_challenge(
                challenge_id=challenge_id,
                owner_user_id=self._owner_user_id,
                host=host if isinstance(host, str) and host else "the site",
                image=image,
                ttl_seconds=ttl_seconds,
                command_sink=self._write_command,
            )
        elif kind == "update":
            image = event.get("image")
            if isinstance(image, str) and image:
                manager.update_challenge(challenge_id, image)
        elif kind == "close":
            reason = str(event.get("reason") or "closed")
            self._open_ids.discard(challenge_id)
            manager.close_challenge(challenge_id, reason)

    def _write_command(self, command: dict[str, Any]) -> None:
        with self._command_lock:
            self._command_seq += 1
            _write_json_atomic(self._dir / f"cmd-{self._command_seq:06d}.json", command)

    def close_all(self, reason: str = "closed") -> None:
        """Read any last events, then close every challenge still shown for this relay."""
        with suppress(Exception):
            self.poll_once()
        for challenge_id in list(self._open_ids):
            manager.close_challenge(challenge_id, reason)
        self._open_ids.clear()
