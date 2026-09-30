#!/usr/bin/env python3
"""
ArtyServer — Flask HTTP control API for ArtyPlayer.

Start directly:
    python3 arty_server.py
    python3 arty_server.py --start-paused

Flask serves the control API on a background thread; the pygame display
loop runs on the main thread. This is required on macOS — Cocoa/AppKit
(which SDL2's video backend drives) aborts with
NSInternalInconsistencyException if a window is created off the main
thread. Designed to be the production entry point for arty.
"""

import argparse
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

from flask import Flask, g, jsonify, request
from werkzeug.exceptions import HTTPException

from player import (
    ArtyPlayer,
    CONFIG_PATH,
    DisplayFileValidationError,
    _delete_display_file,
    _is_valid_uuid_str,
    _list_display_files,
    _load_config,
    _load_display_file,
    _save_display_file,
    _setup_logging,
    _validate_display_file,
)

# ---------------------------------------------------------------------------
# Globals (set in main before Flask starts)
# ---------------------------------------------------------------------------

_player: ArtyPlayer | None = None
_player_lock = threading.Lock()      # serializes state-check-then-act in route handlers
_player_running = threading.Event()  # set for the duration of each _player.run() call
_restart_requested = threading.Event()  # /start (from "stopped") wakes the main-thread loop
_server_start = 0.0
_config_path = CONFIG_PATH
_log: logging.Logger | None = None

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _get_state() -> str:
    """Derive player state. Must be called with _player_lock held."""
    if not _player_running.is_set():
        return "stopped"
    if _player.is_paused:
        return "paused"
    return "playing"


# ---------------------------------------------------------------------------
# Request / response logging
# ---------------------------------------------------------------------------

@app.before_request
def _before_request():
    g.t0 = time.monotonic()


@app.after_request
def _after_request(response):
    ms = (time.monotonic() - g.t0) * 1000
    _log.info(
        "%s %s from %s → %d (%.0fms)",
        request.method, request.path, request.remote_addr,
        response.status_code, ms,
    )
    return response


# ---------------------------------------------------------------------------
# Error handler
# ---------------------------------------------------------------------------

@app.errorhandler(Exception)
def _handle_error(exc):
    # @app.errorhandler(Exception) is broad enough to also catch Flask/
    # Werkzeug's own HTTPException subclasses (404 Not Found, 405 Method
    # Not Allowed, etc.) -- those already carry the right status code and
    # a real message, so pass them through as-is rather than rewriting
    # every one of them as a 500. Only a genuinely unhandled exception
    # (a real bug in a route handler) should become a 500. Confirmed live
    # on bordeaux (Paul): GET /active (a route that didn't exist there
    # yet) was coming back as HTTP 500 instead of 404 before this fix.
    if isinstance(exc, HTTPException):
        return jsonify({"status": "error", "message": exc.description}), exc.code
    _log.error("Unhandled API error: %s", exc, exc_info=True)
    return jsonify({"status": "error", "message": str(exc)}), 500


# ---------------------------------------------------------------------------
# GET /status
# ---------------------------------------------------------------------------

@app.get("/status")
def get_status():
    with _player_lock:
        state = _get_state()
        uptime = round(time.monotonic() - _server_start, 1)

        if state == "stopped" or _player is None:
            return jsonify({
                "state": "stopped",
                "current_image": None,
                "current_image_path": None,
                "transition": None,
                "dwell_remaining_seconds": 0,
                "playlist_position": 0,
                "playlist_total": 0,
                "uptime_seconds": uptime,
                "screen_released": False,
                "display_suspect": False,
            })

        rel = _player.current_image
        return jsonify({
            "state": state,
            "current_image": os.path.basename(rel) if rel else None,
            "current_image_path": os.path.join(_player._image_dir, rel) if rel else None,
            "transition": _player._transition,
            "dwell_remaining_seconds": round(_player.dwell_remaining, 1),
            "playlist_position": _player.playlist_position,
            "playlist_total": _player.playlist_total,
            "uptime_seconds": uptime,
            # True when the Esc hotkey has shrunk the window and handed the
            # screen back locally (independent of the API pause/stop state).
            "screen_released": _player.screen_released,
            # True when the last set_mode() call looked like a wrong/
            # fallback resolution and the player is refusing to go
            # full-screen with it. See player.py's _create_display_surface.
            "display_suspect": _player.display_suspect,
        })


# ---------------------------------------------------------------------------
# POST /start
# ---------------------------------------------------------------------------

@app.post("/start")
def start():
    with _player_lock:
        state = _get_state()
        if state == "playing":
            # _get_state() only distinguishes playing/paused/stopped, so a
            # suspect display (screen released, nothing actually showing)
            # still reads as "playing" here. request_reclaim() is a no-op
            # unless the screen is actually released/suspect, so it's safe
            # to call unconditionally as a "retry if stuck" nudge.
            _player.request_reclaim()
            return jsonify({"status": "ok", "state": "playing"})
        if state == "paused":
            _player.resume()  # also requests reclaim if the screen is released
            return jsonify({"status": "ok", "state": "playing"})
        # stopped — wake the main-thread loop so it calls run() again.
        # (run() must stay on the main thread — see module docstring.)
        _player.reset_for_restart()
        _restart_requested.set()
    return jsonify({"status": "ok", "state": "playing"})


# ---------------------------------------------------------------------------
# POST /stop
# ---------------------------------------------------------------------------

@app.post("/stop")
def stop():
    with _player_lock:
        state = _get_state()
        if state != "stopped":
            _player.stop()
    return jsonify({"status": "ok", "state": "stopped"})


# ---------------------------------------------------------------------------
# POST /pause
# ---------------------------------------------------------------------------

@app.post("/pause")
def pause():
    with _player_lock:
        state = _get_state()
        if state == "stopped":
            return jsonify({"status": "ok", "state": "stopped"})
        _player.pause()
    return jsonify({"status": "ok", "state": "paused"})


# ---------------------------------------------------------------------------
# POST /next
# ---------------------------------------------------------------------------

@app.post("/next")
def next_image():
    with _player_lock:
        state = _get_state()
        if state == "stopped":
            return jsonify({"status": "error", "message": "player is not running"}), 500
        # Peek at the image we're about to advance to before triggering the skip
        next_rel = _player._peek_next(1)
        next_name = os.path.basename(next_rel) if next_rel else None
        _player.next_image()
    return jsonify({"status": "ok", "current_image": next_name})


# ---------------------------------------------------------------------------
# POST /config
# ---------------------------------------------------------------------------

@app.post("/config")
def update_config():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "request body must be a JSON object"}), 500

    with _player_lock:
        updated = _player.update_config(data)

    return jsonify({"status": "ok", "updated": updated})


# ---------------------------------------------------------------------------
# Display files
# ---------------------------------------------------------------------------
#
# Named, versioned "which artwork to show + how to show it" bundles managed
# remotely by Arty Picker. Stored under ~/arty/playlists/ (see player.py's
# PLAYLISTS_DIR); see CLAUDE.md for the schema and activation semantics.
#
# Route ids are taken as plain strings, deliberately NOT Flask's <uuid:...>
# converter — that converter round-trips through uuid.UUID and normalizes to
# lowercase, which would silently break the "id is uppercase, and the
# <id>.json filename must match it exactly" convention Picker relies on. See
# _validate_display_file()'s docstring in player.py.

@app.get("/display-files")
def list_display_files():
    return jsonify(_list_display_files(log=_log))


@app.get("/display-files/<file_id>")
def get_display_file(file_id):
    df = _load_display_file(file_id)
    # macOS's default filesystem (APFS) is case-insensitive-but-preserving,
    # so a request for a different-case id can still resolve to the same
    # file on disk. Guard against that explicitly rather than silently
    # serving content whose "id" doesn't match what was asked for.
    if df is None or df.get("id") != file_id:
        return jsonify({"status": "error", "message": f"no display file with id {file_id!r}"}), 404
    return jsonify(df)


@app.route("/display-files/<file_id>", methods=["PUT", "POST"])
def put_display_file(file_id):
    data = request.get_json(silent=True)
    try:
        validated = _validate_display_file(data, file_id)
    except DisplayFileValidationError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    _save_display_file(validated)
    return jsonify({"status": "ok", "id": file_id})


@app.delete("/display-files/<file_id>")
def delete_display_file(file_id):
    # Same case-insensitive-filesystem guard as GET above: confirm the
    # stored file's own id matches what was requested before deleting it.
    on_disk = _load_display_file(file_id)
    if on_disk is None or on_disk.get("id") != file_id:
        return jsonify({"status": "error", "message": f"no display file with id {file_id!r}"}), 404

    with _player_lock:
        if _player is not None and file_id == _player.active_display_file_id:
            return jsonify({
                "status": "error",
                "message": "cannot delete the active display file — activate a different one first",
            }), 409
        deleted = _delete_display_file(file_id)
        if _player is not None and file_id == _player.pending_display_file_id:
            _player.clear_pending_display_file()
    return jsonify({"status": "ok"})


@app.get("/active")
def get_active():
    if _player is None:
        return jsonify({"active_id": None, "active_name": None, "pending_id": None})
    with _player_lock:
        return jsonify(_player.get_active_display_file_status())


@app.post("/active")
def post_active():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not _is_valid_uuid_str(data.get("id", "")):
        return jsonify({"status": "error", "message": 'body must be {"id": "<uuid>"}'}), 400
    file_id = data["id"]

    if _load_display_file(file_id) is None:
        return jsonify({"status": "error", "message": f"no display file with id {file_id!r}"}), 404

    with _player_lock:
        state = _get_state()
        # "Actively presenting" is stricter than state == "playing":
        # _get_state() can't see screen_released/display_suspect (local-only
        # state — see player.py), so a released/suspect screen would
        # otherwise read as "playing" with nothing actually on screen.
        presenting = state == "playing" and not _player.screen_released and not _player.display_suspect
        if presenting:
            _player.request_apply_display_file(file_id)
            return jsonify({"status": "ok", "mode": "applied"})
        _player.set_pending_display_file(file_id)
        return jsonify({"status": "ok", "mode": "pending"})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _quit_event_pending() -> bool:
    """True if macOS asked us to quit (pygame.QUIT). Safe to call from the
    main thread while the player is stopped; never raises."""
    try:
        import pygame
        if not pygame.display.get_init():
            pygame.display.init()
        return any(e.type == pygame.QUIT for e in pygame.event.get())
    except Exception:
        _log.debug("quit-event poll failed", exc_info=True)
        return False


def main() -> None:
    global _player, _server_start, _config_path, _log

    parser = argparse.ArgumentParser(description="ArtyServer — HTTP control API for ArtyPlayer")
    parser.add_argument(
        "--start-paused",
        action="store_true",
        help="Initialise and pre-warm the player without claiming the screen "
             "at all -- it starts in the same small released window Esc "
             "produces (see player.py's run()), not a fullscreen window "
             "frozen on the first image. Press Esc locally, or POST /start, "
             "to begin.",
    )
    parser.add_argument("--config", default=CONFIG_PATH, help="Path to player_config.json")
    args = parser.parse_args()

    _config_path = args.config
    _log = _setup_logging()
    _server_start = time.monotonic()

    cfg = _load_config(_config_path)
    port = int(cfg.get("api_port", 5757))

    _log.info("ArtyServer starting — port=%d, start_paused=%s", port, args.start_paused)

    _player = ArtyPlayer(config_path=_config_path)

    if args.start_paused:
        _player.pause()
        _log.info("Starting in paused state; send POST /start to begin playback")

    # Flask runs on a background thread. The pygame display loop below
    # owns the main thread for the rest of the process's life — macOS
    # requires that for window/AppKit calls (see module docstring).
    flask_thread = threading.Thread(
        target=lambda: app.run(
            host="0.0.0.0", port=port, debug=False, use_reloader=False, threaded=True
        ),
        name="arty-flask",
        daemon=True,
    )
    flask_thread.start()

    # run() blocks until _stop_event is set, via either POST /stop (in
    # which case we wait here for a POST /start to call it again) or an
    # OS signal (in which case _player.shutdown_requested is set and we
    # let the process exit — daemon threads, including Flask, die with it).
    while True:
        _player_running.set()
        try:
            _player.run()
        except Exception:
            # Don't let a crash in the display loop take the API down with
            # it — log it and fall through to the same "stopped, waiting
            # for /start" state a normal /stop would leave us in.
            _log.error("Player run() crashed", exc_info=True)
        finally:
            _player_running.clear()

        if _player.shutdown_requested:
            _log.info("Shutdown requested, exiting")
            break

        _log.info("Player stopped; waiting for POST /start")
        # Poll with a short timeout rather than blocking indefinitely.
        # _handle_signal() (player.py) only sets flags on the ArtyPlayer
        # instance -- it has no way to also set arty_server.py's
        # _restart_requested, so a SIGTERM/SIGINT received while parked
        # here (not inside _player.run()) would otherwise never wake this
        # wait at all, hanging until a SIGKILL. Confirmed live 2026-09-11:
        # POST /stop, then a plain `kill <pid>`, did not exit the process.
        while not _restart_requested.wait(timeout=0.5):
            if _player.shutdown_requested:
                break
            # macOS Restart/Shut Down asks the app to quit with an Apple
            # Event, which is only delivered while SDL's video subsystem is
            # up and its events are being pumped. Once run() has returned
            # (pygame.quit()) nothing listens, the app "fails to quit", and
            # the restart hangs until Python is force-quit (2026-09-25).
            # Keep a windowless video subsystem alive and poll for QUIT.
            if _quit_event_pending():
                _log.info("Quit event received while stopped")
                _player.request_shutdown()
                break
        _restart_requested.clear()

        if _player.shutdown_requested:
            _log.info("Shutdown requested while stopped, exiting")
            break


if __name__ == "__main__":
    main()
