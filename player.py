#!/usr/bin/env python3
"""
ArtyPlayer — fullscreen artwork slideshow for 4K display.

Run directly or import ArtyPlayer class for HTTP API control.
"""

import argparse
from dataclasses import dataclass
import json
import logging
import os
import random
import signal
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pygame

CONFIG_PATH = "/Users/paulf/arty/player_config.json"
LOG_PATH = "/Users/paulf/arty/player.log"

TEST_DWELL_MIN = 5.0
TEST_DWELL_MAX = 10.0
TEST_TRANSITION_DURATION = 1.0

KB_MAX_ZOOM = 1.08

DEFAULT_CONFIG = {
    "image_directory": "/Users/paulf/arty/processed",
    "state_file": "/Users/paulf/arty/player_state.json",
    "transition": "crossfade",
    "transition_duration_seconds": 2.5,
    "dwell_time_min_seconds": 180,
    "dwell_time_max_seconds": 300,
    "ken_burns_enabled": False,
}

_SUPPORTED_EXTS = {".jpg", ".jpeg", ".png"}


@dataclass
class _KBParams:
    zoom_start: float
    zoom_end: float
    pan_x_start: float   # normalised [-1, 1]
    pan_y_start: float
    pan_x_end: float
    pan_y_end: float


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

def _build_deck(image_dir: str, state: dict | None) -> tuple[list[str], int]:
    """
    Return (playlist, current_index).
    Playlist entries are paths relative to image_dir.
    """
    current_set = set(_scan_images(image_dir))
    if not current_set:
        raise RuntimeError(f"No images found in {image_dir}")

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
        self._fast_mode = fast_mode

        self._image_dir: str = self._config["image_directory"]
        self._state_file: str = self._config["state_file"]
        self._transition: str = self._config.get("transition", "crossfade")
        self._use_ken_burns: bool = (
            bool(self._config.get("ken_burns_enabled", False))
            or self._transition == "ken_burns"
        )

        if fast_mode:
            self._transition_duration = TEST_TRANSITION_DURATION
            self._dwell_min = TEST_DWELL_MIN
            self._dwell_max = TEST_DWELL_MAX
        else:
            self._transition_duration = self._config["transition_duration_seconds"]
            self._dwell_min = self._config["dwell_time_min_seconds"]
            self._dwell_max = self._config["dwell_time_max_seconds"]

        saved_state = _load_state(self._state_file)
        self._playlist, self._index = _build_deck(self._image_dir, saved_state)
        self._snapshot: list[str] = _scan_images(self._image_dir)

        # Display surfaces (main thread only except preload target)
        self._current_surface: pygame.Surface | None = None
        self._next_surface: pygame.Surface | None = None
        self._preload_lock = threading.Lock()
        self._preload_thread: threading.Thread | None = None

        # Control flags
        self._paused = False
        self._pause_lock = threading.Lock()
        self._stop_event = threading.Event()

        # Set after pygame init
        self._screen_w = 3840
        self._screen_h = 2160

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    def _handle_signal(self, signum: int, frame) -> None:
        self._log.info("Received signal %d, initiating shutdown", signum)
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Deck helpers
    # ------------------------------------------------------------------

    def _abs_path(self, rel: str) -> str:
        return os.path.join(self._image_dir, rel)

    def _peek_next(self, offset: int = 1) -> str:
        """Relative path of image at current_index + offset (wraps around)."""
        return self._playlist[(self._index + offset) % len(self._playlist)]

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
    # Ken Burns
    # ------------------------------------------------------------------

    def _pick_kb_params(self) -> _KBParams:
        return _KBParams(
            zoom_start=random.uniform(1.0, KB_MAX_ZOOM),
            zoom_end=random.uniform(1.0, KB_MAX_ZOOM),
            pan_x_start=random.uniform(-1.0, 1.0),
            pan_y_start=random.uniform(-1.0, 1.0),
            pan_x_end=random.uniform(-1.0, 1.0),
            pan_y_end=random.uniform(-1.0, 1.0),
        )

    def _render_kb_frame(
        self, source: pygame.Surface, t: float, params: _KBParams
    ) -> pygame.Surface:
        """
        Return a new screen-sized surface showing source at the Ken Burns
        position for normalised time t in [0, 1].

        A subsurface crop is scaled up — no per-frame full-surface copy.
        source is never modified.
        """
        zoom = params.zoom_start + t * (params.zoom_end - params.zoom_start)
        pan_x = params.pan_x_start + t * (params.pan_x_end - params.pan_x_start)
        pan_y = params.pan_y_start + t * (params.pan_y_end - params.pan_y_start)

        # Window into source (smaller window = more zoom)
        src_w = max(1, int(self._screen_w / zoom))
        src_h = max(1, int(self._screen_h / zoom))
        margin_x = (self._screen_w - src_w) // 2
        margin_y = (self._screen_h - src_h) // 2

        rect_x = margin_x + int(margin_x * pan_x)
        rect_y = margin_y + int(margin_y * pan_y)
        rect_x = max(0, min(rect_x, self._screen_w - src_w))
        rect_y = max(0, min(rect_y, self._screen_h - src_h))

        sub = source.subsurface(pygame.Rect(rect_x, rect_y, src_w, src_h))
        return pygame.transform.scale(sub, (self._screen_w, self._screen_h))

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
        """Dispatch to the configured between-image transition."""
        # "ken_burns" selects fade_to_black as the between-image transition
        effective = "fade_to_black" if self._transition == "ken_burns" else self._transition
        if effective == "fade_to_black":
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

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run(self, demo: bool = False) -> None:
        # --- Demo mode setup ---
        _DEMO_TRANSITIONS = ["crossfade", "fade_to_black", "ken_burns"]
        _DEMO_IMAGES_PER = 3
        demo_t_idx = 0
        demo_count = 0  # images shown in current transition block
        demo_shown = 0  # total images shown in demo

        if demo:
            self._dwell_min = TEST_DWELL_MIN
            self._dwell_max = TEST_DWELL_MAX
            self._transition_duration = TEST_TRANSITION_DURATION
            self._transition = _DEMO_TRANSITIONS[0]
            self._use_ken_burns = self._transition == "ken_burns"
            print(f"\n[DEMO] Transition: {self._transition}", flush=True)

        if self._fast_mode and not demo:
            self._log.warning(
                "FAST MODE: dwell=%.0f-%.0fs, transition=%.1fs",
                self._dwell_min, self._dwell_max, self._transition_duration,
            )

        self._log.info(
            "ArtyPlayer starting — %d images, transition=%s, ken_burns=%s",
            len(self._playlist), self._transition, self._use_ken_burns,
        )

        pygame.init()
        screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
        self._screen_w, self._screen_h = screen.get_size()
        self._log.info("Display initialised at %dx%d", self._screen_w, self._screen_h)

        pygame.display.set_caption("ArtyPlayer")
        pygame.mouse.set_visible(False)
        screen.fill((0, 0, 0))
        pygame.display.flip()

        clock = pygame.time.Clock()

        try:
            current_rel = self._playlist[self._index]
            self._log.info("Loading initial image: %s", current_rel)
            self._current_surface = _make_screen_surface(
                self._abs_path(current_rel), self._screen_w, self._screen_h
            )

            next_rel = self._peek_next(1)
            self._start_preload(next_rel)

            kb_params = self._pick_kb_params() if self._use_ken_burns else None
            dwell_time = random.uniform(self._dwell_min, self._dwell_max)
            dwell_start = time.monotonic()
            last_frame = self._current_surface  # what's currently on-screen (for pause freeze)
            was_paused = False

            self._log.info(
                "Showing %s, dwell=%.1fs, transition=%s",
                current_rel, dwell_time, self._transition,
            )

            while not self._stop_event.is_set():
                for event in pygame.event.get():
                    if event.type == pygame.QUIT:
                        self._stop_event.set()
                    elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                        self._stop_event.set()

                if self._stop_event.is_set():
                    break

                with self._pause_lock:
                    paused = self._paused

                if paused:
                    screen.blit(last_frame, (0, 0))
                    pygame.display.flip()
                    clock.tick(10)
                    was_paused = True
                    continue

                if was_paused:
                    # Restart dwell timer on resume
                    dwell_start = time.monotonic()
                    was_paused = False

                elapsed = time.monotonic() - dwell_start

                if elapsed >= dwell_time:
                    # Capture final KB frame as the outgoing surface for the transition
                    if self._use_ken_burns and kb_params is not None:
                        self._current_surface = self._render_kb_frame(
                            self._current_surface, 1.0, kb_params
                        )

                    incoming = self._wait_for_preload(next_rel)
                    self._do_transition(screen, incoming, clock)

                    if self._stop_event.is_set():
                        break

                    self._advance()
                    current_rel = self._playlist[self._index]
                    self._current_surface = incoming
                    last_frame = incoming

                    screen.blit(self._current_surface, (0, 0))
                    pygame.display.flip()

                    kb_params = self._pick_kb_params() if self._use_ken_burns else None
                    dwell_time = random.uniform(self._dwell_min, self._dwell_max)
                    dwell_start = time.monotonic()
                    self._log.info(
                        "Now showing %s, dwell=%.1fs, transition=%s",
                        current_rel, dwell_time, self._transition,
                    )

                    next_rel = self._peek_next(1)
                    self._start_preload(next_rel)

                    # Demo: advance transition block after N images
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
                            self._use_ken_burns = self._transition == "ken_burns"
                            kb_params = self._pick_kb_params() if self._use_ken_burns else None
                            print(f"\n[DEMO] Transition: {self._transition}", flush=True)

                else:
                    # Dwell rendering
                    if self._use_ken_burns and kb_params is not None:
                        t = elapsed / dwell_time
                        frame = self._render_kb_frame(self._current_surface, t, kb_params)
                        screen.blit(frame, (0, 0))
                        last_frame = frame
                        clock.tick(30)
                    else:
                        screen.blit(self._current_surface, (0, 0))
                        last_frame = self._current_surface
                        clock.tick(2)
                    pygame.display.flip()

        except Exception as exc:
            self._log.exception("Unexpected error in display loop: %s", exc)
            raise
        finally:
            self._log.info("Saving state before shutdown")
            _save_state(self._state_file, self._playlist, self._index, self._snapshot)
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
        help="Cycle through all three transition types (crossfade, fade_to_black, ken_burns), "
             f"{3} images each, then exit",
    )
    parser.add_argument("--config", default=CONFIG_PATH, help="Path to config JSON")
    args = parser.parse_args()

    player = ArtyPlayer(config_path=args.config, fast_mode=args.test or args.demo)
    player.run(demo=args.demo)
    sys.exit(0)
