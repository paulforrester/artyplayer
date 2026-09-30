#!/usr/bin/env python3
"""
ArtyPlayer — fullscreen artwork slideshow for 4K display.

Run directly or import ArtyPlayer class for HTTP API control.
"""

import argparse
import json
import logging
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pygame
import pygame._sdl2.video as _sdl2_video

_ARTY_HOME = Path.home() / "arty"

CONFIG_PATH = str(_ARTY_HOME / "player_config.json")
LOG_PATH = str(_ARTY_HOME / "player.log")

TEST_DWELL_MIN = 5.0
TEST_DWELL_MAX = 10.0
TEST_TRANSITION_DURATION = 2.0

DEFAULT_CONFIG = {
    "image_directory": str(_ARTY_HOME / "processed"),
    "state_file": str(_ARTY_HOME / "player_state.json"),
    "transition": "crossfade",
    "transition_duration_seconds": 4.0,
    "dwell_time_min_seconds": 180,
    "dwell_time_max_seconds": 300,
    "api_port": 5757,
}

_SUPPORTED_EXTS = {".jpg", ".jpeg", ".png"}


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def _setup_logging() -> logging.Logger:
    log_path = Path(LOG_PATH)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("artyplayer")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        fh = RotatingFileHandler(LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=3)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _load_config(config_path: str) -> dict:
    path = Path(config_path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        return dict(DEFAULT_CONFIG)
    with open(path) as f:
        config = json.load(f)
    for key, value in DEFAULT_CONFIG.items():
        config.setdefault(key, value)
    return config


# ---------------------------------------------------------------------------
# Image scanning
# ---------------------------------------------------------------------------

def _scan_images(image_dir: str) -> list[str]:
    """Return sorted relative paths for all supported images under image_dir."""
    base = Path(image_dir)
    paths = []
    for p in base.rglob("*"):
        if p.suffix.lower() in _SUPPORTED_EXTS and p.is_file():
            paths.append(str(p.relative_to(base)))
    return sorted(paths)


# ---------------------------------------------------------------------------
# Shuffle deck
# ---------------------------------------------------------------------------

def _build_deck(current_set: set[str], state: dict | None) -> tuple[list[str], int]:
    """
    Return (playlist, current_index).
    Playlist entries are paths relative to image_dir.

    current_set is the pool to build/rebuild against — normally the full
    catalog (_scan_images(image_dir)), but a display file's activation
    narrows it to a curated subset (see _current_image_set()). Accepting
    the set directly rather than image_dir lets both the startup deck
    build and a live display-file activation share this exact "unplayed
    first, then new, then rest" rebuild logic instead of duplicating it.
    """
    if not current_set:
        raise RuntimeError("No images in current image set")

    if state is None:
        playlist = list(current_set)
        random.shuffle(playlist)
        return playlist, 0

    saved_snapshot = set(state.get("snapshot", []))
    if current_set == saved_snapshot:
        return state["playlist"], state["current_index"]

    # Directory changed: keep unplayed images first, then new, then rest.
    saved_playlist: list[str] = state.get("playlist", [])
    saved_index: int = state.get("current_index", 0)
    old_set = set(saved_playlist)

    unplayed = [p for p in saved_playlist[saved_index + 1:] if p in current_set]
    new_images = [p for p in current_set if p not in old_set]
    remaining = [p for p in current_set if p not in set(unplayed) and p not in set(new_images)]

    random.shuffle(unplayed)
    random.shuffle(new_images)
    random.shuffle(remaining)

    return unplayed + new_images + remaining, 0


def _current_image_set(
    image_dir: str, artworks: list[str] | None, log: logging.Logger | None = None
) -> set[str]:
    """
    Full on-disk catalog, optionally narrowed to a display file's artwork
    list. artworks=None or [] means "show everything" (no active display
    file, or one with an empty list) — returns the unfiltered full scan,
    preserving today's out-of-the-box behavior. Otherwise returns the
    subset of artworks that actually exist under image_dir right now.

    Matching is byte-for-byte (exact set membership) — no case-folding or
    fuzzy matching — since Picker sends exact on-disk relative paths and
    silently "correcting" a mismatch would hide real schema drift (see
    CLAUDE.md). An artwork not yet present locally (e.g. not rsynced to
    this machine yet) is logged, not treated as an error.
    """
    full = set(_scan_images(image_dir))
    if not artworks:
        return full
    missing = [p for p in artworks if p not in full]
    if missing and log is not None:
        shown = missing[:5]
        log.warning(
            "Display file references %d artwork(s) not found under %s: %s%s",
            len(missing), image_dir, shown, ", ..." if len(missing) > 5 else "",
        )
    return {p for p in artworks if p in full}


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

def _load_state(state_file: str) -> dict | None:
    path = Path(state_file)
    if not path.exists():
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _save_state(state_file: str, playlist: list[str], index: int, snapshot: list[str]) -> None:
    path = Path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"playlist": playlist, "current_index": index, "snapshot": snapshot}, f)


# ---------------------------------------------------------------------------
# Display state persistence
# ---------------------------------------------------------------------------
#
# Tracks the last resolution that pygame.display.set_mode() actually handed
# back and that passed the sanity check below, so a later run can tell "SDL
# just reported something different from last time" apart from "this is the
# first run and we have nothing to compare against."

DISPLAY_STATE_PATH = str(_ARTY_HOME / "display_state.json")

# Resolutions SDL/the video driver is known to fall back to when it can't
# read the display's real EDID (e.g. a flaky HDMI handshake on boot). Any of
# these coming back is treated as suspect even with no prior known-good
# resolution on record.
_FALLBACK_RESOLUTIONS = {(1280, 1024), (1024, 768), (800, 600), (640, 480)}


def _load_display_state(path: str = DISPLAY_STATE_PATH) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        with open(p) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _save_display_state(resolution: tuple[int, int], path: str = DISPLAY_STATE_PATH) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        json.dump({"resolution": list(resolution)}, f)


# ---------------------------------------------------------------------------
# Display files
# ---------------------------------------------------------------------------
#
# A display file is a named, versioned bundle of "which artwork to show" +
# "how to show it" (dwell/transition settings), created and managed remotely
# by Arty Picker over the /display-files and /active HTTP API (see
# arty_server.py). One JSON file per display file, keyed by UUID, stored
# under PLAYLISTS_DIR. Empty artworks list, or no display file ever
# created/activated, means "show everything" — the pre-display-files
# default behavior stays the out-of-the-box behavior.
#
# The wire schema is Arty Picker's, already fixed and out of our control —
# field names here (dwell_min_seconds, dwell_max_seconds, transition,
# transition_duration_seconds) are kept exactly as Picker writes them at
# the API boundary; _DISPLAY_FILE_SETTINGS_MAP is the one place that maps
# them to artyplayer's internal config names.

PLAYLISTS_DIR = str(_ARTY_HOME / "playlists")

# Which display file is active/queued, persisted across restarts so a
# /stop -> /start (or a launchd crash-restart) doesn't forget it. Deliberately
# a separate file from player_config.json / player_state.json — this tracks
# *which* display file governs playback, not the resulting settings/deck
# themselves (those get rebuilt from source each time; see ArtyPlayer.__init__
# and _apply_display_file()).
ACTIVE_DISPLAY_FILE_PATH = str(_ARTY_HOME / "active_display_file.json")

# Wire (Picker) settings key -> artyplayer internal config key.
_DISPLAY_FILE_SETTINGS_MAP = {
    "dwell_min_seconds": "dwell_time_min_seconds",
    "dwell_max_seconds": "dwell_time_max_seconds",
    "transition": "transition",
    "transition_duration_seconds": "transition_duration_seconds",
}

_UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)


class DisplayFileValidationError(ValueError):
    """Malformed display-file body or id — the route layer turns this into a 4xx."""


def _is_valid_uuid_str(s: str) -> bool:
    return isinstance(s, str) and bool(_UUID_RE.match(s))


def _validate_display_file(data: dict, url_id: str) -> dict:
    """
    Validate a display-file body against Picker's schema. Raises
    DisplayFileValidationError with a clear message on any problem;
    returns the body unchanged on success (fields are stored byte-for-byte
    as received — key order/casing beyond what's checked here is Picker's
    to define, not ours to rewrite).

    Deliberately does NOT use Flask's <uuid:...> route converter for the
    URL id: that converter round-trips through uuid.UUID, which normalizes
    to lowercase and would silently break the "id is uppercase, and the
    <id>.json filename must match it exactly" convention Picker relies on.
    Both the URL id and the body's id field are handled here as plain
    strings, preserved exactly as given.
    """
    if not isinstance(data, dict):
        raise DisplayFileValidationError("body must be a JSON object")

    required = ["id", "name", "artworks", "settings", "created_at", "updated_at"]
    missing = [k for k in required if k not in data]
    if missing:
        raise DisplayFileValidationError(f"missing required field(s): {', '.join(missing)}")

    file_id = data["id"]
    if not _is_valid_uuid_str(file_id):
        raise DisplayFileValidationError(f"id is not a valid UUID: {file_id!r}")
    if not _is_valid_uuid_str(url_id):
        raise DisplayFileValidationError(f"URL id is not a valid UUID: {url_id!r}")
    if file_id != url_id:
        raise DisplayFileValidationError(
            f"body id {file_id!r} does not match URL id {url_id!r}"
        )

    if not isinstance(data["name"], str) or not data["name"].strip():
        raise DisplayFileValidationError("name must be a non-empty string")

    artworks = data["artworks"]
    if not isinstance(artworks, list) or not all(isinstance(a, str) for a in artworks):
        raise DisplayFileValidationError("artworks must be a list of strings")
    if len(set(artworks)) != len(artworks):
        raise DisplayFileValidationError("artworks contains duplicate entries")

    settings = data["settings"]
    if not isinstance(settings, dict):
        raise DisplayFileValidationError("settings must be an object")
    required_settings = {
        "dwell_min_seconds": (int, float),
        "dwell_max_seconds": (int, float),
        "transition": str,
        "transition_duration_seconds": (int, float),
    }
    for key, types in required_settings.items():
        if key not in settings:
            raise DisplayFileValidationError(f"settings.{key} is required")
        if isinstance(settings[key], bool) or not isinstance(settings[key], types):
            raise DisplayFileValidationError(f"settings.{key} has the wrong type")
    if settings["transition"] not in ("crossfade", "fade_to_black"):
        raise DisplayFileValidationError(
            "settings.transition must be 'crossfade' or 'fade_to_black', "
            f"got {settings['transition']!r}"
        )
    if settings["dwell_min_seconds"] <= 0 or settings["dwell_max_seconds"] <= 0:
        raise DisplayFileValidationError("dwell seconds must be positive")
    if settings["dwell_min_seconds"] > settings["dwell_max_seconds"]:
        raise DisplayFileValidationError("dwell_min_seconds must not exceed dwell_max_seconds")
    if settings["transition_duration_seconds"] <= 0:
        raise DisplayFileValidationError("transition_duration_seconds must be positive")

    if not isinstance(data["created_at"], str) or not isinstance(data["updated_at"], str):
        raise DisplayFileValidationError("created_at/updated_at must be strings")

    return data


def _display_file_path(file_id: str, playlists_dir: str = PLAYLISTS_DIR) -> Path:
    return Path(playlists_dir) / f"{file_id}.json"


def _load_display_file(file_id: str, playlists_dir: str = PLAYLISTS_DIR) -> dict | None:
    path = _display_file_path(file_id, playlists_dir)
    if not path.exists():
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _save_display_file(data: dict, playlists_dir: str = PLAYLISTS_DIR) -> None:
    """Write a validated display file to disk as <id>.json. Write-then-rename
    so a reader never observes a half-written file."""
    path = _display_file_path(data["id"], playlists_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(path)


def _delete_display_file(file_id: str, playlists_dir: str = PLAYLISTS_DIR) -> bool:
    """Remove a display file. Returns False if it didn't exist."""
    path = _display_file_path(file_id, playlists_dir)
    if not path.exists():
        return False
    path.unlink()
    return True


def _list_display_files(
    playlists_dir: str = PLAYLISTS_DIR, log: logging.Logger | None = None
) -> list[dict]:
    """Lightweight summaries (id, name, artwork_count, updated_at) for every
    stored display file — the full artwork list is left out to keep
    GET /display-files small. A file that fails to parse is skipped and
    logged rather than failing the whole listing."""
    base = Path(playlists_dir)
    if not base.exists():
        return []
    summaries = []
    for p in sorted(base.glob("*.json")):
        try:
            with open(p) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            if log is not None:
                log.warning("Skipping unreadable display file %s: %s", p, exc)
            continue
        summaries.append({
            "id": data.get("id", p.stem),
            "name": data.get("name"),
            "artwork_count": len(data.get("artworks", [])),
            "updated_at": data.get("updated_at"),
        })
    return summaries


def _load_active_display_file_state(path: str = ACTIVE_DISPLAY_FILE_PATH) -> tuple[str | None, str | None]:
    """Return (active_id, pending_id) as last persisted, or (None, None)."""
    p = Path(path)
    if not p.exists():
        return None, None
    try:
        with open(p) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None, None
    return data.get("active_id"), data.get("pending_id")


def _save_active_display_file_state(
    active_id: str | None, pending_id: str | None, path: str = ACTIVE_DISPLAY_FILE_PATH
) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        json.dump({"active_id": active_id, "pending_id": pending_id}, f)


# ---------------------------------------------------------------------------
# Surface helpers
# ---------------------------------------------------------------------------

def _make_screen_surface(image_path: str, screen_w: int, screen_h: int) -> pygame.Surface:
    """Load image, scale to fit with letterbox/pillarbox; return full-screen surface."""
    img = pygame.image.load(image_path)
    img_w, img_h = img.get_size()
    scale = min(screen_w / img_w, screen_h / img_h)
    new_w = int(img_w * scale)
    new_h = int(img_h * scale)
    scaled = pygame.transform.smoothscale(img, (new_w, new_h))
    surface = pygame.Surface((screen_w, screen_h))
    surface.fill((0, 0, 0))
    surface.blit(scaled, ((screen_w - new_w) // 2, (screen_h - new_h) // 2))
    return surface


# ---------------------------------------------------------------------------
# ArtyPlayer
# ---------------------------------------------------------------------------

class ArtyPlayer:
    """
    Fullscreen artwork slideshow player.

    Instantiate and call run() to start the display loop.
    pause(), resume(), and stop() are thread-safe for HTTP API use.
    """

    def __init__(self, config_path: str = CONFIG_PATH, fast_mode: bool = False):
        self._log = _setup_logging()
        self._config = _load_config(config_path)
        self._config_path = config_path
        self._fast_mode = fast_mode

        self._image_dir: str = self._config["image_directory"]
        self._state_file: str = self._config["state_file"]

        # Display files: which curated artwork/settings bundle (if any) is
        # active or queued, persisted across restarts (see arty_server.py's
        # /display-files and /active endpoints). An active one recorded from
        # a prior run is loaded and applied right here at startup — its
        # settings are folded into self._config below before the fast_mode
        # branch reads them, and its artwork list narrows the deck build a
        # few lines down. A *pending* one (requested while not presenting,
        # not yet applied) deliberately isn't touched here — see
        # _load_current_and_preload()'s promotion hook in run(), which
        # fires the first time this process actually starts presenting.
        active_id, self._pending_display_file_id = _load_active_display_file_state()
        self._active_display_file_id = active_id
        active_df: dict | None = None
        if active_id is not None:
            active_df = _load_display_file(active_id)
            if active_df is None:
                self._log.error(
                    "Active display file %s is recorded but missing from %s — "
                    "falling back to the full catalog until a new one is activated",
                    active_id, PLAYLISTS_DIR,
                )
                self._active_display_file_id = None
                _save_active_display_file_state(None, self._pending_display_file_id)
            else:
                for wire_key, internal_key in _DISPLAY_FILE_SETTINGS_MAP.items():
                    if wire_key in active_df["settings"]:
                        self._config[internal_key] = active_df["settings"][wire_key]

        self._transition: str = self._config.get("transition", "crossfade")

        if fast_mode:
            self._transition_duration = TEST_TRANSITION_DURATION
            self._dwell_min = TEST_DWELL_MIN
            self._dwell_max = TEST_DWELL_MAX
        else:
            self._transition_duration = self._config["transition_duration_seconds"]
            self._dwell_min = self._config["dwell_time_min_seconds"]
            self._dwell_max = self._config["dwell_time_max_seconds"]

        active_artworks = active_df.get("artworks") if active_df else None
        current_set = _current_image_set(self._image_dir, active_artworks, self._log)
        if not current_set:
            self._log.error(
                "Active display file %s ('%s') has no artwork present locally — "
                "falling back to the full catalog",
                active_id, active_df.get("name") if active_df else None,
            )
            current_set = _current_image_set(self._image_dir, None, self._log)

        saved_state = _load_state(self._state_file)
        self._playlist, self._index = _build_deck(current_set, saved_state)
        self._snapshot: list[str] = sorted(current_set)

        # Display surfaces (main thread only except preload target)
        self._current_surface: pygame.Surface | None = None
        self._next_surface: pygame.Surface | None = None
        self._preload_lock = threading.Lock()
        self._preload_thread: threading.Thread | None = None

        # Dwell timing (updated live by run(); read by status API)
        self._dwell_start = 0.0
        self._dwell_time = 0.0
        self._force_next = threading.Event()
        self._force_prev = threading.Event()

        # Control flags
        self._paused = False
        self._pause_lock = threading.Lock()
        self._stop_event = threading.Event()
        # Set only by an OS signal (SIGTERM/SIGINT) — distinguishes "the
        # process is being shut down" from an API-triggered /stop, which
        # also sets _stop_event but expects a later /start to call run()
        # again. See arty_server.py's main-thread restart loop.
        self._shutdown_requested = threading.Event()

        # Set after pygame init
        self._screen_w = 3840
        self._screen_h = 2160

        # "Give the screen back" state — Esc, or a --start-paused launch
        # (see run()). Setting it is local/keyboard-only and independent of
        # _paused, so pause()/is_paused never touch it. Clearing it can be
        # asked for remotely though: resume()/POST /start call
        # request_reclaim() below, which is the one deliberate bridge
        # between the two — everything else about them stays separate.
        self._screen_released = False
        # Set when the last set_mode() call looks like it returned a wrong
        # (e.g. no-EDID fallback) resolution. See _create_display_surface().
        self._display_suspect = False
        # Set by request_reclaim() (called from resume()/POST /start, off
        # the main thread); consumed by run()'s loop, which is the only
        # place actually allowed to touch pygame's window/display state.
        self._reclaim_requested = threading.Event()
        # The pygame._sdl2.video.Window wrapping the current display surface's
        # window, used to promote/demote between "fullscreen desktop" (true
        # immersive fullscreen, no HDMI mode switch) and a small windowed
        # surface for _release_screen()/_reclaim_screen(). Set in run().
        self._sdl_window: _sdl2_video.Window | None = None
        # `caffeinate` subprocess held only while actually presenting
        # fullscreen (not while released/suspect). See
        # _start_caffeinate()/_stop_caffeinate().
        self._caffeinate_proc: subprocess.Popen | None = None

        # Display files: mirrors request_reclaim()/_reclaim_requested above
        # for a different piece of main-thread-only state. POST /active
        # (Flask thread) calls request_apply_display_file() when the player
        # is actively presenting, which just records the target id and sets
        # this Event; only run()'s loop (main thread) actually mutates
        # self._playlist/_index/_snapshot, to avoid racing the same fields
        # _advance()/_retreat() touch every transition. self._active_display_file_id
        # and self._pending_display_file_id (set above, before the deck build)
        # are set from here on too.
        self._apply_display_file_requested = threading.Event()
        self._pending_apply_target: str | None = None

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    def _handle_signal(self, signum: int, frame) -> None:
        self._log.info("Received signal %d, initiating shutdown", signum)
        self._shutdown_requested.set()
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Deck helpers
    # ------------------------------------------------------------------

    def _abs_path(self, rel: str) -> str:
        return os.path.join(self._image_dir, rel)

    def _peek_next(self, offset: int = 1) -> str:
        """Relative path of image at current_index + offset (wraps around)."""
        return self._playlist[(self._index + offset) % len(self._playlist)]

    def _peek_prev(self, offset: int = 1) -> str:
        """Relative path of image at current_index - offset (wraps around)."""
        return self._playlist[(self._index - offset) % len(self._playlist)]

    def _advance(self) -> None:
        """Increment index; reshuffle deck at boundary ensuring no first/last repeat."""
        last_shown = self._playlist[self._index]
        self._index += 1
        if self._index >= len(self._playlist):
            random.shuffle(self._playlist)
            if self._playlist[0] == last_shown and len(self._playlist) > 1:
                swap = random.randint(1, len(self._playlist) - 1)
                self._playlist[0], self._playlist[swap] = self._playlist[swap], self._playlist[0]
            self._index = 0
        _save_state(self._state_file, self._playlist, self._index, self._snapshot)

    def _retreat(self) -> None:
        """Decrement index, wrapping to the end of the current playlist.

        Unlike _advance(), never reshuffles — going backward walks the same
        already-shuffled order in reverse, which is what makes it "the
        previous image" rather than a new random one. No preload exists for
        this direction (the preloader only ever looks ahead), so the caller
        loads it synchronously; see the K_LEFT handling in run().
        """
        self._index -= 1
        if self._index < 0:
            self._index = len(self._playlist) - 1
        _save_state(self._state_file, self._playlist, self._index, self._snapshot)

    # ------------------------------------------------------------------
    # Display files
    # ------------------------------------------------------------------

    @property
    def active_display_file_id(self) -> str | None:
        return self._active_display_file_id

    @property
    def pending_display_file_id(self) -> str | None:
        return self._pending_display_file_id

    def get_active_display_file_status(self) -> dict:
        """For GET /active: {active_id, active_name, pending_id}."""
        active_id = self._active_display_file_id
        active_name = None
        if active_id is not None:
            df = _load_display_file(active_id)
            active_name = df.get("name") if df else None
        return {
            "active_id": active_id,
            "active_name": active_name,
            "pending_id": self._pending_display_file_id,
        }

    def set_pending_display_file(self, file_id: str) -> None:
        """Record a display file to activate the next time the player starts
        presenting, without touching the live deck/settings now. Thread-safe
        (just a plain-value write + a JSON persist); used by POST /active
        when the player isn't actively presenting (stopped, paused, screen
        released, or display suspect)."""
        self._pending_display_file_id = file_id
        _save_active_display_file_state(self._active_display_file_id, self._pending_display_file_id)

    def clear_pending_display_file(self) -> None:
        """Drop a queued-but-not-yet-applied display file without applying it.

        Used when DELETE /display-files removes the one currently pending —
        otherwise the next presenting-transition would try to promote a
        display file that no longer exists on disk.
        """
        self._pending_display_file_id = None
        _save_active_display_file_state(self._active_display_file_id, self._pending_display_file_id)

    def request_apply_display_file(self, file_id: str) -> None:
        """Ask the main-thread loop to apply a display file live (thread-safe).

        Mirrors request_reclaim(): only sets a target + an Event here. The
        actual playlist/settings mutation happens in _apply_display_file(),
        called from run()'s loop — self._playlist/_index are read every
        frame by the main thread, so rebuilding them from the Flask thread
        would race it exactly like an off-main-thread pygame call would.
        Used by POST /active when the player is actively presenting.
        """
        self._pending_apply_target = file_id
        self._apply_display_file_requested.set()

    def _apply_display_file(self, file_id: str) -> bool:
        """
        Rebuild the shuffle pool and apply settings from a display file.
        Main-thread only — called from run()'s loop, either because
        request_apply_display_file() asked for an immediate live apply, or
        because a pending display file is being promoted as the player
        starts presenting again (see _load_current_and_preload() in run()).

        Reuses _build_deck()'s "unplayed images first, then new, then rest"
        logic against the *current* playlist/index — the same pattern an
        added/removed image on disk already triggers, just fed a display
        file's artwork list instead of a fresh directory scan. Settings are
        applied via update_config(), the same mechanism POST /config uses.

        Returns False (leaving the current pool/settings untouched) if the
        display file is missing, or none of its artwork is present locally
        — logged, never a crash (see _current_image_set()).
        """
        df = _load_display_file(file_id)
        if df is None:
            self._log.error("Cannot apply display file %s: not found on disk", file_id)
            return False

        current_set = _current_image_set(self._image_dir, df.get("artworks") or None, self._log)
        if not current_set:
            self._log.error(
                "Cannot apply display file %s ('%s'): none of its %d artwork(s) "
                "are present locally — keeping the current pool",
                file_id, df.get("name"), len(df.get("artworks", [])),
            )
            return False

        state = {"playlist": self._playlist, "current_index": self._index, "snapshot": self._snapshot}
        self._playlist, self._index = _build_deck(current_set, state)
        self._snapshot = sorted(current_set)
        _save_state(self._state_file, self._playlist, self._index, self._snapshot)

        updates = {
            internal_key: df["settings"][wire_key]
            for wire_key, internal_key in _DISPLAY_FILE_SETTINGS_MAP.items()
            if wire_key in df.get("settings", {})
        }
        self.update_config(updates)

        self._active_display_file_id = file_id
        self._pending_display_file_id = None
        _save_active_display_file_state(self._active_display_file_id, self._pending_display_file_id)

        self._log.info(
            "Applied display file '%s' (%s): %d artwork(s), settings=%s",
            df.get("name"), file_id, len(self._playlist), updates,
        )
        return True

    # ------------------------------------------------------------------
    # Preloading
    # ------------------------------------------------------------------

    def _preload_worker(self, rel: str) -> None:
        try:
            surface = _make_screen_surface(self._abs_path(rel), self._screen_w, self._screen_h)
            with self._preload_lock:
                self._next_surface = surface
        except Exception as exc:
            self._log.error("Preload failed for %s: %s", rel, exc)
            with self._preload_lock:
                self._next_surface = None

    def _start_preload(self, rel: str) -> None:
        if self._preload_thread and self._preload_thread.is_alive():
            self._preload_thread.join(timeout=1.0)
        with self._preload_lock:
            self._next_surface = None
        self._preload_thread = threading.Thread(
            target=self._preload_worker, args=(rel,), daemon=True
        )
        self._preload_thread.start()

    def _wait_for_preload(self, next_rel: str) -> pygame.Surface:
        """Return the preloaded surface, loading synchronously if preload failed."""
        if self._preload_thread:
            self._preload_thread.join(timeout=10.0)
        with self._preload_lock:
            surface = self._next_surface
        if surface is None:
            self._log.warning("Preload unavailable for %s, loading synchronously", next_rel)
            surface = _make_screen_surface(self._abs_path(next_rel), self._screen_w, self._screen_h)
        return surface

    # ------------------------------------------------------------------
    # Transitions
    # ------------------------------------------------------------------

    def _crossfade(
        self, screen: pygame.Surface, incoming: pygame.Surface, clock: pygame.time.Clock
    ) -> None:
        fps = 30
        total_frames = max(1, int(fps * self._transition_duration))
        for frame in range(1, total_frames + 1):
            if self._stop_event.is_set():
                break
            alpha = int(255 * frame / total_frames)
            screen.blit(self._current_surface, (0, 0))
            incoming.set_alpha(alpha)
            screen.blit(incoming, (0, 0))
            pygame.display.flip()
            clock.tick(fps)

    def _fade_to_black(
        self, screen: pygame.Surface, incoming: pygame.Surface, clock: pygame.time.Clock
    ) -> None:
        fps = 30
        half_frames = max(1, int(fps * self._transition_duration / 2))
        black = pygame.Surface((self._screen_w, self._screen_h))
        black.fill((0, 0, 0))

        # Phase 1: current → black
        for frame in range(1, half_frames + 1):
            if self._stop_event.is_set():
                return
            black.set_alpha(int(255 * frame / half_frames))
            screen.blit(self._current_surface, (0, 0))
            screen.blit(black, (0, 0))
            pygame.display.flip()
            clock.tick(fps)

        # Hold on black one frame
        screen.fill((0, 0, 0))
        pygame.display.flip()
        clock.tick(fps)

        # Phase 2: black → incoming
        for frame in range(1, half_frames + 1):
            if self._stop_event.is_set():
                return
            black.set_alpha(int(255 * (half_frames - frame) / half_frames))
            screen.blit(incoming, (0, 0))
            screen.blit(black, (0, 0))
            pygame.display.flip()
            clock.tick(fps)

    def _do_transition(
        self, screen: pygame.Surface, incoming: pygame.Surface, clock: pygame.time.Clock
    ) -> None:
        if self._transition == "fade_to_black":
            self._fade_to_black(screen, incoming, clock)
        else:
            self._crossfade(screen, incoming, clock)

    # ------------------------------------------------------------------
    # Public control (thread-safe)
    # ------------------------------------------------------------------

    def pause(self) -> None:
        with self._pause_lock:
            if not self._paused:
                self._paused = True
                self._log.info("Player paused")

    def resume(self) -> None:
        with self._pause_lock:
            if self._paused:
                self._paused = False
                self._log.info("Player resumed")
        self.request_reclaim()

    def request_reclaim(self) -> None:
        """
        Ask the display loop to (re)claim the screen — used by resume() and
        by POST /start. No-op unless the screen is currently released (Esc,
        or started paused — see run()) or the last resolution check looked
        suspect; harmless to call otherwise. Actually creating/promoting
        the window has to happen on the main thread, so this just sets an
        Event that run()'s loop picks up (see _reclaim_requested).
        """
        if self._screen_released or self._display_suspect:
            self._reclaim_requested.set()

    def stop(self) -> None:
        self._stop_event.set()

    @property
    def current_image(self) -> str | None:
        """Relative path of the currently displayed image."""
        if not self._playlist:
            return None
        return self._playlist[self._index]

    @property
    def is_paused(self) -> bool:
        with self._pause_lock:
            return self._paused

    def request_shutdown(self) -> None:
        """Ask the process to exit (same effect as SIGTERM); used for the
        macOS quit Apple Event, which arrives as pygame.QUIT."""
        self._shutdown_requested.set()

    @property
    def shutdown_requested(self) -> bool:
        """True once an OS signal (not an API /stop) has asked to exit."""
        return self._shutdown_requested.is_set()

    @property
    def screen_released(self) -> bool:
        """True while the Esc hotkey has shrunk the window and handed the screen back.

        Plain bool read from another thread — same GIL-is-good-enough
        rationale as the dwell properties below; only run() (main thread)
        ever writes it.
        """
        return self._screen_released

    @property
    def display_suspect(self) -> bool:
        """True if the last set_mode() call looks like a wrong/fallback resolution."""
        return self._display_suspect

    @property
    def dwell_remaining(self) -> float:
        """Seconds until next transition. GIL makes the float reads safe enough for status."""
        if self._dwell_time == 0.0:
            return 0.0
        return max(0.0, self._dwell_time - (time.monotonic() - self._dwell_start))

    @property
    def playlist_position(self) -> int:
        return self._index + 1

    @property
    def playlist_total(self) -> int:
        return len(self._playlist)

    def next_image(self) -> None:
        """Skip to the next image immediately (thread-safe). Works while paused."""
        self._force_next.set()

    def previous_image(self) -> None:
        """Go back to the previous image immediately (thread-safe). Works while paused."""
        self._force_prev.set()

    def update_config(self, updates: dict) -> dict:
        """Apply runtime config updates and persist to player_config.json."""
        _UPDATABLE = {
            "transition": str,
            "transition_duration_seconds": float,
            "dwell_time_min_seconds": float,
            "dwell_time_max_seconds": float,
        }
        accepted: dict = {}
        for key, value in updates.items():
            if key not in _UPDATABLE:
                continue
            cast = _UPDATABLE[key](value)
            accepted[key] = cast
            self._config[key] = cast
            if key == "transition":
                self._transition = cast
            elif key == "transition_duration_seconds":
                self._transition_duration = cast
            elif key == "dwell_time_min_seconds":
                self._dwell_min = cast
            elif key == "dwell_time_max_seconds":
                self._dwell_max = cast
        if accepted:
            with open(self._config_path, "w") as f:
                json.dump(self._config, f, indent=2)
        return accepted

    def reset_for_restart(self) -> None:
        """Prepare the player for a fresh run() call after stop(). Thread-safe."""
        self._stop_event.clear()
        self._force_next.clear()
        self._force_prev.clear()
        self._dwell_start = 0.0
        self._dwell_time = 0.0
        self._current_surface = None
        self._next_surface = None
        self._screen_released = False
        self._display_suspect = False
        self._reclaim_requested.clear()
        with self._pause_lock:
            self._paused = False

    # ------------------------------------------------------------------
    # Display setup / screen release (Esc hotkey)
    # ------------------------------------------------------------------

    def _start_caffeinate(self) -> None:
        """
        Hold a `caffeinate -dis` assertion for as long as artwork is
        actually being presented fullscreen.

        Needed because `pygame._sdl2.video.Window.set_fullscreen(desktop=
        True)` puts the window in a normal ("fullscreen desktop") macOS
        Space rather than the old exclusive `pygame.FULLSCREEN`. Confirmed
        live on bordeaux 2026-09-10: with that change, the display loop's
        own dwell/auto-advance timer would go for 10+ minutes without
        firing at all -- every single transition in the log was a manual
        Esc/next/previous, never an "(auto)" one -- consistent with macOS
        throttling (App Nap / window-occlusion timer suspension) a window
        that isn't the frontmost/visible one, something exclusive
        fullscreen apps are normally exempt from. `caffeinate` with no
        wrapped command just holds its power assertions until killed
        (`man caffeinate`), so start/stop bracket exactly the "actually
        showing content" periods -- released/suspect time isn't held
        awake, matching the rest of this feature's give-the-screen-back
        philosophy. No new dependency: caffeinate ships with macOS.
        """
        if self._caffeinate_proc is not None and self._caffeinate_proc.poll() is None:
            return  # already running
        try:
            self._caffeinate_proc = subprocess.Popen(["/usr/bin/caffeinate", "-d", "-i", "-s"])
        except OSError as exc:
            self._log.warning("Could not start caffeinate (%s) -- continuing without it", exc)
            self._caffeinate_proc = None

    def _stop_caffeinate(self) -> None:
        """Release the caffeinate assertion started by _start_caffeinate(). Safe to call repeatedly."""
        if self._caffeinate_proc is None:
            return
        if self._caffeinate_proc.poll() is None:
            self._caffeinate_proc.terminate()
            try:
                self._caffeinate_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._caffeinate_proc.kill()
        self._caffeinate_proc = None

    def _create_display_surface(self) -> tuple[pygame.Surface, int, int, bool]:
        """
        Create the main display window and sanity-check the resolution SDL
        hands back.

        Two-step approach: first open a plain borderless window
        (`pygame.NOFRAME`) sized to the current desktop resolution, then —
        only once the resolution passes the sanity check below — promote it
        to true immersive fullscreen via `pygame._sdl2.video.Window.
        set_fullscreen(desktop=True)`. That's SDL's "fullscreen desktop"
        mode: it hides the menu bar and Dock like exclusive `pygame.
        FULLSCREEN` does, but does it by resizing the existing window to
        the display's *current* mode rather than calling
        SDL_SetWindowDisplayMode to switch the actual video mode — it's
        that mode-switch call, not "being fullscreen" per se, that forces
        macOS to renegotiate the HDMI link with the TV on every start.
        That renegotiation is what silently fell back to 1280x1024 between
        two otherwise identical restarts (2026-09-10). Checking the
        resolution before promoting (rather than after) means a bad
        reading never gets presented as a fullscreen Space at all.

        Returns (screen, width, height, resolution_ok). `get_desktop_sizes()`
        is trusted as ground truth for "what resolution is the display
        actually at right now" — the resolution can legitimately change
        between one call and the next (the user changed it in System
        Settings while the screen was released, confirmed live
        2026-09-10) and arty should just adopt that, not fight it. Only a
        known SDL no-EDID fallback size (a genuine symptom of a flaky HDMI
        negotiation, not something anyone would deliberately pick for a TV)
        refuses to go fullscreen — instead it logs clearly and returns a
        small, obviously-a-diagnostic-window surface with resolution_ok=
        False, so that specific failure reads as "arty is refusing to
        guess" rather than as a silent wrong-resolution wallpaper. Any
        other change from the last-recorded resolution is logged (not
        treated as an error) and `~/arty/display_state.json` is updated —
        that file is purely informational now (for telling a real display
        problem apart from an intentional change later), not a gate.

        IMPORTANT: the check above runs against
        `pygame.display.get_desktop_sizes()`, queried before any window
        exists — NOT against a `set_mode()` surface's own `get_size()`.
        Those can legitimately disagree: a plain (non-fullscreen) window
        sized to the full desktop gets clamped short by macOS so it
        doesn't cover the menu bar once *any* other window has existed in
        the process (confirmed by direct testing on bordeaux 2026-09-10 —
        a second `set_mode((3840, 2160), pygame.NOFRAME)` call came back
        3840x2107, a 53px "menu bar" shortfall, purely from having
        previously toggled fullscreen-desktop once and back). That
        shortfall self-corrects the moment `set_fullscreen(desktop=True)`
        is called, so checking it here would have flagged every Esc
        reclaim as a "wrong resolution" even though the display never
        changed — exactly what happened when this was first tested live.

        Callers that already have artwork loaded must re-render it after a
        successful call here (see run()'s _try_reclaim()) — this only
        sizes the window/surface, it doesn't know about or touch
        self._current_surface.
        """
        desktop_sizes = pygame.display.get_desktop_sizes()
        target_w, target_h = desktop_sizes[0] if desktop_sizes else (self._screen_w, self._screen_h)

        if (target_w, target_h) in _FALLBACK_RESOLUTIONS:
            self._log.error(
                "Desktop reported %dx%d, a known SDL no-EDID fallback size. "
                "Refusing to go fullscreen — staying windowed with a small "
                "diagnostic surface instead. Check the HDMI cable/EDID, "
                "then press Esc or POST /start to retry.",
                target_w, target_h,
            )
            pygame.display.set_caption("ArtyPlayer — display check needed")
            diag = pygame.display.set_mode((560, 200), pygame.RESIZABLE)
            self._sdl_window = _sdl2_video.Window.from_display_module()
            diag.fill((40, 10, 10))
            font = pygame.font.SysFont(None, 22)
            known_good = _load_display_state().get("resolution")
            for i, line in enumerate([
                f"Desktop reported {target_w}x{target_h} — a known bad fallback size.",
                f"Last known-good resolution: {tuple(known_good) if known_good else 'none recorded yet'}.",
                "Check the HDMI connection, then press Esc or POST /start to retry.",
            ]):
                diag.blit(font.render(line, True, (240, 200, 200)), (16, 16 + i * 30))
            pygame.display.flip()
            return diag, target_w, target_h, False

        known_good = _load_display_state().get("resolution")
        if known_good is not None and list(known_good) != [target_w, target_h]:
            self._log.info(
                "Desktop resolution changed: %s -> %dx%d. Adopting it.",
                tuple(known_good), target_w, target_h,
            )
        _save_display_state((target_w, target_h))
        screen = pygame.display.set_mode((target_w, target_h), pygame.NOFRAME, vsync=1)
        self._sdl_window = _sdl2_video.Window.from_display_module()
        self._sdl_window.set_fullscreen(desktop=True)
        screen = pygame.display.get_surface()
        actual_w, actual_h = screen.get_size()
        pygame.display.set_caption("ArtyPlayer")
        self._start_caffeinate()
        return screen, actual_w, actual_h, True

    def _release_screen(self, screen: pygame.Surface | None) -> pygame.Surface:
        """
        Instantly give the screen back.

        Shrinks the window to a small corner-sized surface and stops
        drawing artwork — no Flask round-trip, no launchd, no confirmation.
        Triggered by the Esc hotkey, or by run() at startup when the player
        was constructed already paused (arty_server.py --start-paused) —
        `screen` is unused (accepted only so both call sites can pass
        whatever surface they currently have, including None before any
        window has ever been created) and `self._sdl_window` being None on
        that first call makes the set_windowed() below a safe no-op. This
        is lighter than `curl .../stop`: it never tears down/reinitialises
        the SDL video subsystem, so it can't trigger the
        fullscreen-renegotiation problem a full stop+restart can (see
        _create_display_surface).
        """
        self._stop_caffeinate()
        if self._sdl_window is not None:
            self._sdl_window.set_windowed()
        small = pygame.display.set_mode((480, 160), pygame.RESIZABLE)
        self._sdl_window = _sdl2_video.Window.from_display_module()
        pygame.display.set_caption("ArtyPlayer — paused (Esc to resume)")
        small.fill((20, 20, 20))
        font = pygame.font.SysFont(None, 22)
        for i, line in enumerate([
            "ArtyPlayer paused - screen released.",
            "Press Esc to resume, or POST /start.",
        ]):
            small.blit(font.render(line, True, (230, 230, 230)), (16, 16 + i * 26))
        pygame.display.flip()
        self._screen_released = True
        self._log.info(
            "Screen released (window shrunk to %dx%d, playback paused)",
            *small.get_size(),
        )
        return small

    def _reclaim_screen(self) -> tuple[pygame.Surface, bool]:
        """Restore the full fullscreen window and resume playback.

        Triggered by the Esc hotkey or by a POST /start (via resume() ->
        request_reclaim() -> _reclaim_requested, consumed in run()'s loop).
        """
        screen, w, h, ok = self._create_display_surface()
        self._screen_released = False
        self._display_suspect = not ok
        if ok:
            screen.fill((0, 0, 0))
            pygame.display.flip()
            self._log.info("Screen reclaimed at %dx%d", w, h)
        return screen, ok

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run(self, demo: bool = False) -> None:
        # --- Demo mode setup ---
        _DEMO_TRANSITIONS = ["crossfade", "fade_to_black"]
        _DEMO_IMAGES_PER = 3
        demo_t_idx = 0
        demo_count = 0
        demo_shown = 0

        if demo:
            self._dwell_min = TEST_DWELL_MIN
            self._dwell_max = TEST_DWELL_MAX
            self._transition_duration = TEST_TRANSITION_DURATION
            self._transition = _DEMO_TRANSITIONS[0]
            print(f"\n[DEMO] Transition: {self._transition}", flush=True)

        if self._fast_mode and not demo:
            self._log.warning(
                "FAST MODE: dwell=%.0f-%.0fs, transition=%.1fs",
                self._dwell_min, self._dwell_max, self._transition_duration,
            )

        self._log.info(
            "ArtyPlayer starting — %d images, transition=%s",
            len(self._playlist), self._transition,
        )

        pygame.init()

        if self.is_paused:
            # Constructed already paused (arty_server.py --start-paused):
            # go straight to the released (small-window) state instead of
            # claiming the screen and only then freezing on the first
            # image. The old behavior still opened a fullscreen window
            # immediately on every launch — exactly the "takes over the
            # display too aggressively" complaint this was meant to fix,
            # just moved to startup instead of during playback. Esc or
            # POST /start reclaims it the same way as any other release.
            screen = self._release_screen(None)
            resolution_ok = False  # nothing validated yet; reclaim will check
            self._log.info(
                "Starting paused: screen not claimed at launch — "
                "press Esc or POST /start to begin"
            )
        else:
            screen, self._screen_w, self._screen_h, resolution_ok = self._create_display_surface()
            self._display_suspect = not resolution_ok
            self._log.info(
                "Display initialised at %dx%d (resolution_ok=%s)",
                self._screen_w, self._screen_h, resolution_ok,
            )
            pygame.mouse.set_visible(False)
            if resolution_ok:
                screen.fill((0, 0, 0))
                pygame.display.flip()

        clock = pygame.time.Clock()

        try:
            current_rel: str | None = None
            next_rel: str | None = None
            dwell_time = 0.0
            dwell_start = time.monotonic()
            self._dwell_time = 0.0
            self._dwell_start = dwell_start

            def _load_current_and_preload() -> None:
                nonlocal current_rel, next_rel, dwell_time, dwell_start
                # Promote a pending display file (POST /active while not
                # presenting) right as the player starts presenting again —
                # this function is called from every such transition (first
                # start, Esc/API reclaim, resume). A live apply while
                # *already* presenting goes through _apply_display_file_requested
                # below instead, not here.
                if self._pending_display_file_id is not None:
                    pending = self._pending_display_file_id
                    applied = self._apply_display_file(pending)
                    if not applied:
                        # One-shot: don't keep retrying a broken/missing
                        # pending id on every future presenting-transition.
                        self._pending_display_file_id = None
                        _save_active_display_file_state(
                            self._active_display_file_id, self._pending_display_file_id
                        )
                    self._log.info(
                        "%s pending display file %s while starting to present",
                        "Applied" if applied else "Discarded unavailable", pending,
                    )
                current_rel = self._playlist[self._index]
                self._log.info("Loading initial image: %s", current_rel)
                self._current_surface = _make_screen_surface(
                    self._abs_path(current_rel), self._screen_w, self._screen_h
                )
                next_rel = self._peek_next(1)
                self._start_preload(next_rel)
                dwell_time = random.uniform(self._dwell_min, self._dwell_max)
                dwell_start = time.monotonic()
                self._dwell_time = dwell_time
                self._dwell_start = dwell_start
                self._log.info(
                    "Showing %s, dwell=%.1fs, transition=%s",
                    current_rel, dwell_time, self._transition,
                )

            if resolution_ok:
                _load_current_and_preload()

            was_paused = False
            # Primed True when we start up already suspect, so the first
            # successful reclaim resets the dwell timer instead of counting
            # time spent stuck on the diagnostic screen against it.
            was_screen_released = self._display_suspect

            def _try_reclaim() -> None:
                nonlocal screen
                screen, ok = self._reclaim_screen()
                if ok:
                    self._screen_w, self._screen_h = screen.get_size()
                    # Always re-render the current image at whatever size we
                    # just detected -- not just on the very first load. The
                    # display can legitimately change resolution while the
                    # screen is released (the user changed it in System
                    # Settings, or a real HDMI renegotiation happened), and
                    # _create_display_surface() already re-queries
                    # get_desktop_sizes() fresh on every reclaim. Skipping
                    # this when current_rel was already set left a stale
                    # surface sized for the OLD resolution on screen --
                    # confirmed live 2026-09-10: changing the Mac's display
                    # resolution while paused, then unpausing, showed the
                    # old-sized artwork oversized/misfit on the new canvas.
                    # _load_current_and_preload() re-derives current_rel from
                    # self._index (unchanged), so this doesn't skip ahead --
                    # it just reloads the same image at the current size and
                    # resets the dwell timer.
                    _load_current_and_preload()

            while not self._stop_event.is_set():
                for event in pygame.event.get():
                    if event.type == pygame.QUIT:
                        # macOS sends a quit Apple Event on Restart/Shut Down
                        # (and Cmd-Q); SDL turns it into pygame.QUIT. Treat it
                        # like SIGTERM so arty_server.py exits instead of
                        # parking and waiting for POST /start, which hangs
                        # the reboot.
                        self.request_shutdown()
                        self._stop_event.set()
                    elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                        if self._screen_released or self._display_suspect:
                            _try_reclaim()
                        else:
                            screen = self._release_screen(screen)
                    elif event.type == pygame.KEYDOWN and event.key == pygame.K_RIGHT:
                        self.next_image()
                    elif event.type == pygame.KEYDOWN and event.key == pygame.K_LEFT:
                        self.previous_image()

                if self._stop_event.is_set():
                    break

                # A display file was activated while actively presenting
                # (POST /active -> request_apply_display_file(), off the
                # Flask thread). Apply it here, on the main thread, same as
                # _reclaim_requested below -- rebuilding self._playlist/_index
                # off-thread would race the reads later in this loop.
                if self._apply_display_file_requested.is_set():
                    self._apply_display_file_requested.clear()
                    target = self._pending_apply_target
                    self._pending_apply_target = None
                    if target and self._apply_display_file(target):
                        # Current image keeps dwelling undisturbed; only the
                        # *next* selection needs to come from the new pool.
                        next_rel = self._peek_next(1)
                        self._start_preload(next_rel)

                # Esc-released, started paused, or a bad/fallback resolution:
                # don't draw artwork, just idle in the small diagnostic/paused
                # window. Cleared by Esc above, or remotely by POST /start
                # (resume() -> request_reclaim() -> _reclaim_requested).
                if self._screen_released or self._display_suspect:
                    if self._reclaim_requested.is_set():
                        self._reclaim_requested.clear()
                        _try_reclaim()
                    was_screen_released = True
                    clock.tick(10)
                    continue

                if was_screen_released:
                    dwell_start = time.monotonic()
                    self._dwell_start = dwell_start
                    was_screen_released = False

                # Read _force_next/_force_prev before the pause check so
                # next/previous work while paused.
                force_next = self._force_next.is_set()
                if force_next:
                    self._force_next.clear()
                force_prev = self._force_prev.is_set()
                if force_prev:
                    self._force_prev.clear()
                    if force_next:
                        # Both fired between frames (e.g. two rapid key
                        # presses) -- next wins, prev is dropped rather than
                        # doing two transitions back to back.
                        force_prev = False

                with self._pause_lock:
                    paused = self._paused

                if paused and not (force_next or force_prev):
                    screen.blit(self._current_surface, (0, 0))
                    pygame.display.flip()
                    clock.tick(10)
                    was_paused = True
                    continue

                if was_paused and not (force_next or force_prev):
                    dwell_start = time.monotonic()
                    self._dwell_start = dwell_start
                    was_paused = False

                elapsed = time.monotonic() - dwell_start

                if force_next or force_prev or elapsed >= dwell_time:
                    if force_prev:
                        # No preloader for this direction -- load synchronously,
                        # same fallback path _wait_for_preload uses when the
                        # forward preload isn't ready yet.
                        target_rel = self._peek_prev(1)
                        incoming = _make_screen_surface(
                            self._abs_path(target_rel), self._screen_w, self._screen_h
                        )
                    else:
                        incoming = self._wait_for_preload(next_rel)
                    self._do_transition(screen, incoming, clock)

                    if self._stop_event.is_set():
                        break

                    if force_prev:
                        self._retreat()
                    else:
                        self._advance()
                    current_rel = self._playlist[self._index]
                    self._current_surface = incoming

                    screen.blit(self._current_surface, (0, 0))
                    pygame.display.flip()

                    dwell_time = random.uniform(self._dwell_min, self._dwell_max)
                    dwell_start = time.monotonic()
                    self._dwell_time = dwell_time
                    self._dwell_start = dwell_start
                    self._log.info(
                        "Now showing %s (%s), dwell=%.1fs, transition=%s",
                        current_rel,
                        "previous" if force_prev else ("skip" if force_next else "auto"),
                        dwell_time, self._transition,
                    )

                    next_rel = self._peek_next(1)
                    self._start_preload(next_rel)

                    # next/previous while paused: stay paused on the new image
                    if (force_next or force_prev) and paused:
                        was_paused = True

                    if demo:
                        demo_shown += 1
                        demo_count += 1
                        if demo_shown >= len(_DEMO_TRANSITIONS) * _DEMO_IMAGES_PER:
                            self._stop_event.set()
                            break
                        if demo_count >= _DEMO_IMAGES_PER:
                            demo_count = 0
                            demo_t_idx += 1
                            self._transition = _DEMO_TRANSITIONS[demo_t_idx]
                            print(f"\n[DEMO] Transition: {self._transition}", flush=True)

                else:
                    screen.blit(self._current_surface, (0, 0))
                    pygame.display.flip()
                    clock.tick(10)

        except Exception as exc:
            self._log.exception("Unexpected error in display loop: %s", exc)
            raise
        finally:
            self._log.info("Saving state before shutdown")
            _save_state(self._state_file, self._playlist, self._index, self._snapshot)
            # Release the screen exactly like the Esc hotkey does -- demotes
            # out of SDL's "fullscreen desktop" Space (self._sdl_window.
            # set_windowed()) before anything is torn down. Calling
            # pygame.quit() directly, as this code used to, destroyed the
            # window while it was still occupying its own fullscreen Space
            # instead of being cleanly handed back first, leaving a frozen
            # frame of the last image on screen -- visible e.g. over Screen
            # Share -- even though the process had genuinely stopped. Esc's
            # _release_screen() already solves exactly this for the
            # Esc-pause case (see its docstring); a full stop via POST
            # /stop or an OS signal needs the same treatment, not just a
            # window close. _release_screen() also stops caffeinate, so the
            # explicit call below is a harmless no-op safety net in case
            # nothing was ever displayed this run (e.g. resolution_ok was
            # False at startup).
            self._release_screen(screen)
            self._stop_caffeinate()
            pygame.quit()
            self._log.info("ArtyPlayer shutdown complete")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ArtyPlayer — fullscreen artwork slideshow")
    parser.add_argument(
        "--test",
        action="store_true",
        help=f"Fast mode: dwell {TEST_DWELL_MIN:.0f}-{TEST_DWELL_MAX:.0f}s, "
             f"transition {TEST_TRANSITION_DURATION:.1f}s",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Cycle through both transition types (crossfade, fade_to_black), "
             f"{3} images each, then exit",
    )
    parser.add_argument("--config", default=CONFIG_PATH, help="Path to config JSON")
    args = parser.parse_args()

    player = ArtyPlayer(config_path=args.config, fast_mode=args.test or args.demo)
    player.run(demo=args.demo)
    sys.exit(0)
