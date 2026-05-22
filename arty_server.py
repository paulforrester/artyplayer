#!/usr/bin/env python3
"""
ArtyServer — Flask HTTP control API for ArtyPlayer.

Start directly:
    python3 arty_server.py
    python3 arty_server.py --start-paused

The player runs in a background thread; Flask serves the control API on
the main thread. Designed to be the production entry point for arty.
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

from player import ArtyPlayer, CONFIG_PATH, _load_config, _setup_logging

# ---------------------------------------------------------------------------
# Globals (set in main before Flask starts)
# ---------------------------------------------------------------------------

_player: ArtyPlayer | None = None
_player_thread: threading.Thread | None = None
_player_lock = threading.Lock()   # protects _player and _player_thread refs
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
    if _player_thread is None or not _player_thread.is_alive():
        return "stopped"
    if _player.is_paused:
        return "paused"
    return "playing"


def _launch_thread() -> threading.Thread:
    """Start player.run() in a daemon thread. Call with _player_lock held."""
    def _run():
        try:
            _player.run()
        except Exception as exc:
            _log.error("Player thread crashed: %s", exc, exc_info=True)

    t = threading.Thread(target=_run, name="arty-player", daemon=True)
    t.start()
    return t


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
        })


# ---------------------------------------------------------------------------
# POST /start
# ---------------------------------------------------------------------------

@app.post("/start")
def start():
    global _player_thread
    with _player_lock:
        state = _get_state()
        if state == "playing":
            return jsonify({"status": "ok", "state": "playing"})
        if state == "paused":
            _player.resume()
            return jsonify({"status": "ok", "state": "playing"})
        # stopped — reset and relaunch
        _player.reset_for_restart()
        _player_thread = _launch_thread()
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
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    global _player, _player_thread, _server_start, _config_path, _log

    parser = argparse.ArgumentParser(description="ArtyServer — HTTP control API for ArtyPlayer")
    parser.add_argument(
        "--start-paused",
        action="store_true",
        help="Initialise and pre-warm the player without beginning playback. "
             "Useful so the display is ready the moment the TV input is switched.",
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

    _player_thread = _launch_thread()

    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
