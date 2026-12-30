"""HTTP routes for the interactive captcha relay."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from flask import jsonify, request, session

from shelfmark.bypass.captcha_relay import manager as captcha_manager
from shelfmark.core.logger import setup_logger
from shelfmark.core.request_helpers import get_session_db_user_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from flask import Flask

logger = setup_logger(__name__)

_ROUTE_ERRORS = (OSError, RuntimeError, TypeError, ValueError)


def register_captcha_routes(
    app: Flask,
    login_required: Callable,
    *,
    resolve_status_scope: Callable[..., tuple[bool, int | None, bool]],
) -> None:
    """Register the challenge click, drag, and cancel endpoints."""

    def _actor() -> tuple[int | None, bool]:
        is_admin, _scope_user_id, _can_access_status = resolve_status_scope()
        # resolve_status_scope reports no DB id for admins; the session still has the
        # real id that Socket.IO records for the admin's connections.
        return get_session_db_user_id(session), bool(is_admin)

    def _unit_coordinate(body: dict[str, Any], key: str) -> float | None:
        value = body.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            return None
        return number

    def _click_coordinates() -> tuple[float, float] | None:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return None
        x = _unit_coordinate(body, "x")
        y = _unit_coordinate(body, "y")
        if x is None or y is None:
            return None
        return x, y

    def _drag_coordinates() -> tuple[float, float, float, float] | None:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return None
        start_x = _unit_coordinate(body, "start_x")
        start_y = _unit_coordinate(body, "start_y")
        end_x = _unit_coordinate(body, "end_x")
        end_y = _unit_coordinate(body, "end_y")
        if start_x is None or start_y is None or end_x is None or end_y is None:
            return None
        return start_x, start_y, end_x, end_y

    @app.route("/api/captcha/challenges", methods=["GET"])
    @login_required
    def list_captcha_challenges() -> Any:
        actor_user_id, is_admin = _actor()
        return jsonify(
            {
                "challenges": captcha_manager.pending_for(
                    actor_user_id=actor_user_id, is_admin=is_admin
                )
            }
        )

    @app.route("/api/captcha/challenges/<challenge_id>/click", methods=["POST"])
    @login_required
    def click_captcha_challenge(challenge_id: str) -> Any:
        coordinates = _click_coordinates()
        if coordinates is None:
            return jsonify({"error": "Click coordinates must be numbers from 0 to 1."}), 400
        actor_user_id, is_admin = _actor()
        try:
            result = captcha_manager.submit_click(
                challenge_id,
                coordinates[0],
                coordinates[1],
                actor_user_id=actor_user_id,
                is_admin=is_admin,
            )
        except _ROUTE_ERRORS:
            logger.exception("Could not queue captcha click")
            return jsonify({"error": "Could not send the click. Try again."}), 503
        if result == "not_found":
            return jsonify({"error": "This challenge is no longer active."}), 404
        if result == "forbidden":
            return jsonify({"error": "Not allowed to solve this challenge."}), 403
        return jsonify({"status": "sent"}), 202

    @app.route("/api/captcha/challenges/<challenge_id>/drag", methods=["POST"])
    @login_required
    def drag_captcha_challenge(challenge_id: str) -> Any:
        coordinates = _drag_coordinates()
        if coordinates is None:
            return jsonify({"error": "Drag coordinates must be numbers from 0 to 1."}), 400
        actor_user_id, is_admin = _actor()
        try:
            result = captcha_manager.submit_drag(
                challenge_id,
                *coordinates,
                actor_user_id=actor_user_id,
                is_admin=is_admin,
            )
        except _ROUTE_ERRORS:
            logger.exception("Could not queue captcha drag")
            return jsonify({"error": "Could not send the drag. Try again."}), 503
        if result == "not_found":
            return jsonify({"error": "This challenge is no longer active."}), 404
        if result == "forbidden":
            return jsonify({"error": "Not allowed to solve this challenge."}), 403
        return jsonify({"status": "sent"}), 202

    @app.route("/api/captcha/challenges/<challenge_id>/cancel", methods=["POST"])
    @login_required
    def cancel_captcha_challenge(challenge_id: str) -> Any:
        actor_user_id, is_admin = _actor()
        result = captcha_manager.cancel_challenge(
            challenge_id,
            actor_user_id=actor_user_id,
            is_admin=is_admin,
        )
        if result == "not_found":
            return jsonify({"status": "closed"})
        if result == "forbidden":
            return jsonify({"error": "Not allowed to solve this challenge."}), 403
        return jsonify({"status": "cancelled"})
