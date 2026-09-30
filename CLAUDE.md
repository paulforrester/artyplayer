@~/development/dev-practices/branching.md
@~/development/dev-practices/doc-conventions.md

# artyplayer — Claude Code guide

**Version:** 2.2 — Last updated 2026-09-25

## Project layout

```
player.py                  # ArtyPlayer class + __main__ entry point
arty_server.py             # Production entry point — player thread + Flask API
com.arty.player.plist      # launchd agent for auto-start on login
~/arty/processed/          # Source images — READ ONLY, separate project, do not modify
~/arty/                    # Runtime files (config, state, log) — outside the repo
```

Images live one level deep under artist subdirectories:
`~/arty/processed/<artist_name>/<title_id>.jpg`

`_scan_images()` uses `Path.rglob` (not a non-recursive scan) because there are no images at the top level.

## Running

### Production

```bash
python3 arty_server.py              # player thread + Flask API on port 5757
python3 arty_server.py --start-paused   # pre-warm, don't claim the screen at all (see below)
```

### Development / player only

```bash
python3 player.py --test    # 5–10s dwell, 2s transition — fast cycling
python3 player.py --demo    # cycles both transitions, 3 images each, then exits
python3 player.py           # normal timing (3–5 min dwell, 4s transition)
```

Use `--test` for any work that just needs to confirm the loop runs. Use `--demo` to visually evaluate a specific transition.

## Architecture

`ArtyPlayer` owns the pygame display loop — `run()` blocks until stopped.

`arty_server.py` runs `run()` on the **main thread** and serves Flask on a
background thread — the reverse of the original design:

```
main thread       ArtyPlayer.run() — blocks in the display loop, restarted
                   in a loop after each /stop, until process shutdown
daemon thread      Flask (threaded=True) — handles concurrent API requests
```

**This split is required, not stylistic.** On macOS, Cocoa/AppKit (which
SDL2's video backend drives for window creation) aborts the process with
`NSInternalInconsistencyException: ... setting the main menu on a
non-main thread` if `pygame.display.set_mode()` runs off the main thread.
The original version ran `run()` in a daemon thread and crashed on every
launch under `arty_server.py` (though not under `player.py` directly,
where the display loop already was the main thread) — first hit deploying
to bordeaux 2026-09-09. Any future change that touches how/where `run()`
is invoked needs to preserve "pygame calls always happen on the main
thread," including across a /stop → /start restart.

### Main-thread restart loop

`main()` doesn't call `_player.run()` once — it loops:
```python
while True:
    _player.run()                       # blocks until _stop_event is set
    if _player.shutdown_requested:      # set only by an OS signal, not /stop
        break
    while not _restart_requested.wait(timeout=0.5):  # set by POST /start when stopped
        if _player.shutdown_requested:
            break
    _restart_requested.clear()
    if _player.shutdown_requested:
        break
```
`_stop_event` (in `ArtyPlayer`) is set by both `/stop` and an OS signal —
either way `run()` returns and calls `pygame.quit()`. What differs is
what happens next: an OS signal also sets `_player.shutdown_requested`,
so the loop breaks and the process exits (daemon threads, including
Flask, die with it). A plain `/stop` leaves `shutdown_requested` false,
so the loop instead waits for `/start` to call `_player.reset_for_restart()`
and set `_restart_requested`, then calls `run()` again — on the same main
thread, satisfying the macOS constraint on every restart, not just the
first launch.

**Why the wait is polled, not a plain blocking `.wait()`:** `_handle_signal()`
(in `player.py`) only sets flags on the `ArtyPlayer` instance
(`_stop_event`, `_shutdown_requested`) — it has no reference to
`arty_server.py`'s `_restart_requested` Event and can't set it. A plain
`_restart_requested.wait()` with no timeout, received here while the
player is already stopped (not inside `run()`), would therefore never
wake up on a SIGTERM/SIGINT — nothing else would ever set or time out
that wait. Confirmed live 2026-09-11: `POST /stop`, then a plain `kill
<pid>`, left the process running indefinitely; it took a `kill -9` to
actually stop it. Polling with a short timeout and checking
`shutdown_requested` on each wake keeps the normal `/start` path
effectively instant (still wakes immediately when `_restart_requested`
is set) while capping a signal's response time at that timeout instead
of never.

### Server-side locking

`_player_lock` (a `threading.Lock`) in `arty_server.py` serializes the
check-then-act sequence in route handlers (e.g. "if stopped, reset and
signal a restart"). `_player_running` (a `threading.Event`, set only
while `_player.run()` is actually executing) replaces the old
`_player_thread.is_alive()` check — `_get_state()` reads it and must be
called with `_player_lock` held.

`ArtyPlayer` itself uses:
- `_pause_lock` — protects `_paused` flag
- `_preload_lock` — serialises preloader thread access to `_next_surface`
- `_force_next` — a `threading.Event` for immediate advance (checked before the pause gate, so `/next` works while paused)
- `_shutdown_requested` — a `threading.Event`, set only by `_handle_signal`; distinguishes "process is exiting" from an API `/stop` for the main-thread restart loop above

### Player restart after /stop

`reset_for_restart()` clears `_stop_event`, `_force_next`, cached surfaces, dwell state, and `_paused` so `run()` can be called again on the same instance without re-instantiating. (`_shutdown_requested` is untouched — restart only happens when it's already false.)

### /next while paused

`_force_next` is read before the pause check inside `run()`. The transition executes even when paused, then `was_paused` is re-set so the player holds on the new image. Dwell timer resets properly on next resume.

## Transitions

Two between-image transitions are implemented:

| Config value | Method | Notes |
|---|---|---|
| `crossfade` | `_crossfade` | Direct alpha blend at 30 fps |
| `fade_to_black` | `_fade_to_black` | Symmetric fade out/in through black at 30 fps |

All dispatch goes through `_do_transition()`. Default duration is 4.0 s (2 s per phase for fade_to_black).

## Display files (2026-09-11)

A **display file** is a named, versioned bundle of "which artwork to
show" + "how to show it" (dwell time, transition), created and managed
remotely by **Arty Picker** (built independently, running on a different
machine) over HTTP. Before this, `_scan_images()` rglobbing all of
`~/arty/processed/` was the *only* playlist source; a display file lets
Picker curate a subset and its own timing/transition settings, pushed to
artyplayer over the internal WireGuard network (no auth, consistent with
the rest of this API).

**Empty `artworks` list, or no display file ever created/activated, means
"show everything"** — the pre-display-files default behavior is
unchanged and stays the out-of-the-box experience.

### Schema

One JSON file per display file, stored as `<id>.json` under
`~/arty/playlists/` (`PLAYLISTS_DIR` in `player.py`). This is Picker's
schema exactly, already fixed and out of our control — field names are
kept byte-for-byte at the API boundary rather than renamed to artyplayer's
internal config names (`_DISPLAY_FILE_SETTINGS_MAP` is the one place that
maps them):

```json
{
  "artworks": ["vincent_van_gogh/self_portrait_80607.jpg", "..."],
  "created_at": "2026-09-11T15:20:08Z",
  "id": "AB8C4189-101D-41BD-B4C8-FA93F8FFB101",
  "name": "Paul's Favorites",
  "settings": {
    "dwell_max_seconds": 30,
    "dwell_min_seconds": 15,
    "transition": "crossfade",
    "transition_duration_seconds": 1
  },
  "updated_at": "2026-09-11T15:20:08Z"
}
```

- `id` is an uppercase, hyphenated UUID string (Swift's `UUID().uuidString`);
  the `<id>.json` filename matches it exactly.
- `artworks` entries are relative paths exactly matching the on-disk
  layout under `~/arty/processed/` (lowercase, underscore-separated
  artist folders, accents preserved) — matched byte-for-byte against
  `_scan_images()`'s output, never case-folded or fuzzy-matched. A
  mismatch is either genuinely-not-synced-yet artwork (see Edge cases) or
  real schema drift Picker needs to fix — silently "correcting" it would
  hide the latter.
- `settings` keys are exactly `dwell_min_seconds`, `dwell_max_seconds`,
  `transition` (`"crossfade"` or `"fade_to_black"` — see Transitions
  above), `transition_duration_seconds`.

### Endpoints (`arty_server.py`)

| Endpoint | Behavior |
|---|---|
| `GET /display-files` | List all — lightweight summaries only (`id`, `name`, `artwork_count`, `updated_at`), not full artwork lists |
| `GET /display-files/<id>` | Full content of one. 404 if unknown |
| `PUT /display-files/<id>` | Idempotent create-or-replace. Body's `id` must match the URL id (exact string match) or it's rejected — this is Picker's primary write path |
| `POST /display-files/<id>` | Alias for `PUT`, same route/handler, no divergent semantics |
| `DELETE /display-files/<id>` | Remove. 409 if it's the currently *active* one — activate something else first, no silent fallback |
| `GET /active` | `{"active_id", "active_name", "pending_id"}` — `pending_id` is null when nothing's queued |
| `POST /active` | Body `{"id": "<uuid>"}`. Applies immediately or queues as pending — see Activation semantics |

`PUT`/`POST` only ever write the stored file — they never implicitly
reactivate it even if the id being written is already active. Activation
(`POST /active`) is the only path that changes what's actually showing.

### Activation semantics

- **Actively presenting** (state is `"playing"` *and* `screen_released`
  and `display_suspect` are both false — `_get_state()` alone can't see
  those two, since they're local-only) → `POST /active` applies
  **immediately**: `ArtyPlayer._apply_display_file()` rebuilds the
  shuffle pool via `_build_deck()`'s existing "unplayed images first,
  then new, then rest" logic (the same rebuild an added/removed image on
  disk already triggers, just fed a display file's artwork list instead
  of a fresh directory scan) and applies settings via the existing
  `update_config()` — no parallel mechanism. The image currently on
  screen keeps its dwell undisturbed; only the *next* selection comes
  from the new pool.
- **Not presenting** (stopped, paused, screen released, or display
  suspect) → the id is just recorded as pending (`set_pending_display_file()`),
  no reclaim is forced. It's promoted the next time the player actually
  starts presenting — reusing `_load_current_and_preload()`, the one hook
  that already fires on every such transition (first start, Esc/API
  reclaim via `_try_reclaim()`, and `resume()`) — rather than a new
  polling mechanism.
- **Main-thread constraint, same as everywhere else in this file**:
  `self._playlist`/`self._index` are read every frame by `run()`'s main
  thread, so mutating them from the Flask thread would race exactly like
  an off-main-thread pygame call would. `request_apply_display_file()`
  mirrors `request_reclaim()`: it just sets `self._pending_apply_target`
  and a `threading.Event` (`_apply_display_file_requested`); only
  `run()`'s loop actually calls `_apply_display_file()`.
- `active_display_file_id`/`pending_display_file_id` are persisted to
  `~/arty/active_display_file.json` (`ACTIVE_DISPLAY_FILE_PATH`) on every
  change, separately from `player_config.json`/`player_state.json` —
  this file tracks *which* display file governs playback, not the
  resulting settings/deck (those are always rebuilt from source: the
  active display file's content + a fresh `_scan_images()`). This is what
  makes a pending activation survive a `/stop` → `/start` cycle or a
  launchd crash-restart.

### Edge cases

- **Artwork referenced but not yet present locally** (not yet rsynced by
  the separate Ansible-driven deploy) — `_current_image_set()` logs what's
  missing and builds the pool from whatever subset *is* present. If
  *none* of a display file's artwork is present locally, `_apply_display_file()`
  logs an error and leaves the current pool/settings untouched rather
  than crashing on an empty deck.
- **Malformed input** — `_validate_display_file()` rejects (400, via
  `DisplayFileValidationError`) a bad/missing UUID, a URL/body id
  mismatch, missing required fields, duplicate `artworks` entries, an
  unknown `transition` value, or a non-positive/inverted dwell range.
  Never half-applies.
- **macOS's default filesystem (APFS) is case-insensitive-but-preserving**
  — confirmed directly (`AB8C4189.json` and `ab8c4189.json` resolve to the
  same inode on bordeaux's default volume). A naive `<id>.json` lookup
  would therefore silently serve/delete the right file even for a
  wrong-case request, contradicting Picker's "id is uppercase, exact
  match" convention. `GET`/`DELETE /display-files/<id>` guard against
  this explicitly: after the filesystem lookup, the loaded file's own
  `"id"` field is compared against the requested id string, and a
  mismatch is treated as 404 rather than served. (`PUT`/`POST`'s
  URL-vs-body id check in `_validate_display_file()` is a pure string
  comparison before any filesystem access, so it was never affected.)
  Also why the Flask route uses `<file_id>` (a plain string), never
  `<uuid:file_id>` — that converter round-trips through `uuid.UUID`,
  which normalizes to lowercase and would silently break the same
  exact-match convention.

### New symbols

| Symbol | Purpose |
|---|---|
| `PLAYLISTS_DIR` | `~/arty/playlists/` — where `<id>.json` display files are stored |
| `ACTIVE_DISPLAY_FILE_PATH` | `~/arty/active_display_file.json` — persists `active_id`/`pending_id` across restarts |
| `_DISPLAY_FILE_SETTINGS_MAP` | Wire (Picker) settings key → artyplayer internal config key |
| `DisplayFileValidationError` | Raised by `_validate_display_file()`; the route layer turns it into a 400 |
| `_is_valid_uuid_str()` | Shape check used for both the URL id and the body's `id` field |
| `_validate_display_file(data, url_id)` | Full schema validation; returns the body unchanged or raises |
| `_current_image_set(image_dir, artworks, log)` | Full catalog, or narrowed to a display file's artwork list (missing ones logged, not crashed on) |
| `_load_display_file()` / `_save_display_file()` / `_delete_display_file()` / `_list_display_files()` | Storage CRUD under `PLAYLISTS_DIR` |
| `_load_active_display_file_state()` / `_save_active_display_file_state()` | Persist `(active_id, pending_id)` |
| `ArtyPlayer.active_display_file_id` / `.pending_display_file_id` | Read-only properties for the route layer |
| `ArtyPlayer.get_active_display_file_status()` | Backs `GET /active` |
| `ArtyPlayer.set_pending_display_file()` | Queues an id for promotion on the next presenting-transition |
| `ArtyPlayer.clear_pending_display_file()` | Drops a queued id without applying it (used when it's deleted while pending) |
| `ArtyPlayer.request_apply_display_file()` | Thread-safe handoff to `run()`'s loop for an immediate live apply |
| `ArtyPlayer._apply_display_file()` | Main-thread-only: rebuilds the deck + applies settings; returns `False` without crashing if the file is missing or none of its artwork is present locally |
| `_build_deck()` (changed) | Now takes `current_set: set[str]` directly instead of `image_dir`, so the startup deck build and a live display-file activation share one rebuild implementation |

## Key design decisions

- **`vsync=1` on `set_mode()`** — synchronises frame flips with the display's vertical blank interval, eliminating tearing/scanline artefacts during transitions.
- **`run()` must execute on the main thread** — macOS Cocoa/AppKit hard-aborts if SDL2 creates its window off the main thread. See Architecture below for how `arty_server.py` structures itself around this.
- **Preloading** — a daemon background thread loads the next image while the current one is displayed. The main thread waits up to 10s before falling back to synchronous load.
- **State file** stores the full shuffled playlist + current index + a snapshot of filenames. On restart: if the snapshot matches, resume exactly. If images were added/removed, rebuild with unplayed images first.
- **No `.convert()`** on image load — deferred to avoid SDL thread-safety issues on macOS.
- **Resume resets dwell timer** — `was_paused` flag in the run loop detects the paused→running transition and resets `dwell_start`.
- **`update_config()` persists immediately** — writes the full config JSON after applying any accepted keys, so a restart picks up the last runtime change.
- **`pygame._sdl2.video.Window.set_fullscreen(desktop=True)`, not exclusive `pygame.FULLSCREEN`** — `_create_display_surface()` opens a plain `pygame.NOFRAME` window sized to `pygame.display.get_desktop_sizes()`, then promotes *that same window* to SDL's "fullscreen desktop" mode via the `_sdl2` `Window` API (`self._sdl_window`). This still hides the menu bar/Dock like exclusive `pygame.FULLSCREEN`, but resizes the window to the display's *current* mode instead of calling `SDL_SetWindowDisplayMode` to switch the actual video mode — it's that mode-switch call, not "being fullscreen" per se, that forces macOS to renegotiate the HDMI link with the TV on every start. That renegotiation is what produced two different `Display initialised at ...` resolutions across consecutive, code-unchanged restarts on the TV (1920x1080 then a 1280x1024 no-EDID fallback, 2026-09-10). An earlier version of this used a plain `pygame.NOFRAME` window with no `_sdl2` promotion — that avoided the renegotiation but never hid the menu bar/Dock, so it visibly "ran in a window" instead of looking fullscreen (confirmed live on bordeaux 2026-09-10; Paul wanted true fullscreen back, hence the `_sdl2` promotion).
- **Display resolution isn't trusted blindly, and is checked against `get_desktop_sizes()`, never a windowed surface's `get_size()`** — `_create_display_surface()` checks the desktop resolution against a fixed set of known SDL/no-EDID fallback sizes (1280x1024, 1024x768, 800x600, 640x480) and against `~/arty/display_state.json`'s last-trusted resolution, *before* creating any window. A mismatch logs an error and shows a small diagnostic window instead of going fullscreen — `self._display_suspect` gates the main loop the same way `_screen_released` does (see below). Checking `get_desktop_sizes()` rather than a `set_mode()` surface's own size is load-bearing, not stylistic: a plain (non-fullscreen) `NOFRAME` window requested at the full desktop size comes back *shorter* than the true resolution (confirmed on bordeaux: 3840x2160 desktop → a second `set_mode` call returned 3840x2107, a 53px "menu bar" shortfall) the moment any other window has existed earlier in the process — e.g. every Esc reclaim, which recreates the window after `_release_screen()`'s small window. That shortfall self-corrects the instant `set_fullscreen(desktop=True)` is called, so validating against it made every reclaim falsely look like a wrong resolution (hit live 2026-09-10, fixed same day). `get_desktop_sizes()` stayed correct throughout in direct testing and is queried before any window exists, so it isn't subject to this clamping at all.
- **Esc hotkey releases the screen without Flask/launchd** — `_release_screen()`/`_reclaim_screen()` toggle `self._screen_released`, checked in `run()`'s event loop before the pause/dwell logic. Deliberately kept independent of `self._paused` (API-driven pause) so the two don't interfere with each other. `_release_screen()` calls `self._sdl_window.set_windowed()` before shrinking, and `_reclaim_screen()` (via `_create_display_surface()`) promotes back to `set_fullscreen(desktop=True)` — the fullscreen state and the window object are always transitioned together, never resized while still in the other mode. Unlike the pre-Esc-hotkey behavior (Esc called `self._stop_event.set()`, a full stop), this never tears down/reinitialises the SDL video subsystem, so it can't trip the fullscreen-renegotiation issue above. `screen_released` and `display_suspect` are exposed as `ArtyPlayer` properties and surfaced in `GET /status` for remote visibility into local-only state.
- **Left/Right arrow keys for previous/next, symmetric with the existing `/next` API** — `K_RIGHT`/`K_LEFT` in `run()`'s event loop call `self.next_image()`/`self.previous_image()`, which just set `_force_next`/`_force_prev` (checked, like `_force_next` always was, before the pause gate so they work while paused). Going forward reshuffles at the playlist boundary (`_advance()`); going backward (`_retreat()`) deliberately does **not** reshuffle — it walks the same already-shuffled order in reverse, which is what makes it "the previous image" instead of a new random one. There's no preload for the backward direction (the preloader only ever looks ahead), so `_retreat()`'s target image loads synchronously in `run()`, the same fallback path `_wait_for_preload()` uses when the forward preload isn't ready. If both directions fire in the same frame (e.g. two fast key presses), next wins and prev is dropped rather than queuing two transitions.
- **`--start-paused` now means "don't claim the screen at all," not "claim it but freeze"** — `run()` checks `self.is_paused` *before* calling `_create_display_surface()`; if already paused (only possible via `arty_server.py --start-paused` calling `pause()` before `run()` is ever invoked — see below for why that's the only case), it calls `_release_screen(None)` directly instead, going straight to the small released window. The pre-2026-09-10 behavior still opened a fullscreen window immediately at every launch, just frozen on the first image — exactly the "takes over the display too aggressively" problem this whole feature set exists to fix, just relocated to startup. `_release_screen()` accepts `screen: pygame.Surface | None` for this reason (there's no prior surface yet on this path), and works because `self._sdl_window` is still `None` at that point, making the `set_windowed()` call inside it a safe no-op. `resolution_ok` is forced `False` in this branch so `_load_current_and_preload()` is skipped (same lazy-load-on-reclaim pattern already used for `display_suspect`).
- **`request_reclaim()` bridges the API thread and the Esc-only release state** — `resume()` (called by `POST /start` when state is `"paused"`) and the `/start` handler's `"playing"` branch (which can't otherwise distinguish "actually playing" from "screen released but `_paused` is False," since `_get_state()` only has three coarse states) both call `self.request_reclaim()`, a no-op unless `_screen_released` or `_display_suspect` is set. It just sets `self._reclaim_requested` — an `Event`, since the actual pygame/window calls (`_reclaim_screen()`) can only happen on the main thread inside `run()`'s loop, never from the Flask thread. This is *why* `--start-paused` only ever leaves `self.is_paused` True: `reset_for_restart()` (called by every `/start`-from-stopped and by the main-thread restart loop) unconditionally clears `_paused`, so the "start released" branch above can only ever fire on the very first `run()` call after process launch, never on a `/stop`→`/start` restart cycle.
- **`caffeinate` held while (and only while) actually presenting fullscreen** — `_start_caffeinate()`/`_stop_caffeinate()` spawn/kill a bare `caffeinate -d -i -s` subprocess (no wrapped command — `caffeinate` just holds its power assertions until killed, per `man caffeinate`), started right after `_create_display_surface()` promotes to `set_fullscreen(desktop=True)` and stopped at the top of `_release_screen()` (and in `run()`'s `finally`, in case of an unclean exit while still fullscreen). This exists because moving off exclusive `pygame.FULLSCREEN` to `set_fullscreen(desktop=True)` (see above) put ArtyPlayer's window in a normal "fullscreen desktop" macOS Space rather than the specially-exempted exclusive-fullscreen mode — and a normal Space's window can get its timers throttled by macOS (App Nap / window-occlusion suspension) once it isn't the frontmost/visible window. Confirmed live 2026-09-10: over 45+ minutes of real use, *every single* logged transition was a manual "(skip)"/"(previous)", never an "(auto)" one — including a 12-minute stretch with a 23s dwell time that only ended when a key was pressed. `caffeinate`'s assertions are the standard, dependency-free (it ships with macOS) fix for a background/non-frontmost process getting starved like this. Bracketing it to released/suspect time being *excluded* keeps this aligned with the rest of the feature's give-the-screen-back philosophy — the display can still sleep normally while arty isn't actually showing anything.
- **`_handle_error()` passes real HTTP status codes through, it doesn't rewrite everything as 500** — `@app.errorhandler(Exception)` is broad enough to also catch Flask/Werkzeug's own `HTTPException` subclasses (a 404 for an unknown route, a 405 for a wrong method, etc.), so it checks `isinstance(exc, HTTPException)` first and returns `exc.code`/`exc.description` unchanged for those, only falling through to a logged-and-500 response for a genuinely unhandled exception. This bug existed since `arty_server.py`'s very first commit but went unnoticed until Arty Picker started hitting not-yet-deployed routes — confirmed live against bordeaux: `GET /active` (a route bordeaux didn't have yet) came back `HTTP 500` with a "404 Not Found" message baked into the 500 body, instead of a real `404`.

## New player.py additions (added with HTTP API)

| Symbol | Purpose |
|---|---|
| `dwell_remaining` property | Seconds left on current image's dwell; 0 if not displaying |
| `playlist_position` property | 1-based current index in playlist |
| `playlist_total` property | Total images in current playlist |
| `next_image()` | Sets `_force_next` for immediate advance |
| `previous_image()` | Sets `_force_prev` for immediate advance backward (K_LEFT) |
| `update_config(updates)` | Applies and persists a dict of runtime config changes |
| `reset_for_restart()` | Prepares a stopped player instance for re-run |
| `_peek_next(n)` | Returns relative path of the nth upcoming image without advancing |
| `_peek_prev(n)` | Returns relative path of the nth previous image without retreating |
| `_retreat()` | Decrements the playlist index (wraps, no reshuffle) for K_LEFT |
| `_config_path` | Stored for `update_config()` to persist changes |
| `_dwell_start`, `_dwell_time` | Track current image's dwell for `dwell_remaining` |

## Esc hotkey / display safeguards (2026-09-10)

| Symbol | Purpose |
|---|---|
| `screen_released` property | True while Esc has shrunk the window and paused drawing; local, independent of `is_paused` |
| `display_suspect` property | True when the last `set_mode()` result looked like a wrong/fallback resolution |
| `_sdl_window` | `pygame._sdl2.video.Window` wrapping the current display window; used to promote/demote fullscreen-desktop mode |
| `_create_display_surface()` | Sanity-checks the desktop resolution (against `get_desktop_sizes()`, before any window exists); opens the window and promotes to `set_fullscreen(desktop=True)` if OK, else returns a small diagnostic window |
| `_release_screen(screen)` | Esc/startup handler: `self._sdl_window.set_windowed()` (no-op if `None`) then shrinks to a small window, sets `_screen_released`. `screen` may be `None` (startup, before any window exists) |
| `_reclaim_screen()` | Esc/API handler: re-runs `_create_display_surface()` (windowed → validate → promote), clears `_screen_released` |
| `request_reclaim()` | Thread-safe: sets `_reclaim_requested` if released/suspect, else no-op. Called by `resume()` and `arty_server.py`'s `/start` |
| `_reclaim_requested` | `Event` consumed inside `run()`'s loop (main thread only touches pygame/window state); set by `request_reclaim()` |
| `DISPLAY_STATE_PATH` / `_load_display_state()` / `_save_display_state()` | Persist the last-trusted resolution to `~/arty/display_state.json` |
| `_FALLBACK_RESOLUTIONS` | Known SDL/no-EDID fallback sizes treated as suspect on sight |

Esc no longer calls `self._stop_event.set()` (a full stop) — see Key design
decisions above. SIGTERM/SIGINT and `POST /stop` still fully stop the
player as before (the local Esc-hotkey path is the one that changed to a
release-in-place); as of 2026-09-11 the shutdown path in `run()`'s
`finally` block also calls `_release_screen()` before `pygame.quit()`,
so a full stop releases the screen the same way Esc does instead of
leaving a frozen frame behind — see the 2026-09-11 entry below.

**2026-09-10, same day, after live testing:** the first cut of this used
plain `pygame.NOFRAME` with no `_sdl2` promotion (no menu-bar hiding) and
validated against the windowed surface's `get_size()` (which falsely
flagged every Esc reclaim as a wrong resolution — see Key design decisions
above for both). Both were fixed same day via direct testing on bordeaux
before merging.

## launchd service

`com.arty.player.plist` is a LaunchAgent that starts `arty_server.py --start-paused` on login and restarts on crash (ThrottleInterval 10s). `com.arty.player.bordeaux.plist` is the same thing generated for bordeaux (`.venv` python, `paul` account paths) — install it as `com.arty.player.plist` there, per its own header comment. It wasn't tracked in this repo until 2026-09-10; before that it only existed on bordeaux itself.

```bash
cp com.arty.player.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.arty.player.plist
```

Logs: `~/arty/launchd.log`. Python path in the plist must match `which python3`.

**Deployment to bordeaux (or any future target) now lives in the
`ansible` repo, not here** — `arty-deploy.yml` (added 2026-09-11) handles
provisioning, code sync + LaunchAgent restart, and processed-artwork
sync, reusing this exact plist shape as a Jinja template
(`templates/com.arty.player.plist.j2`). See that repo's
`arty-deploy-design.md` for the full design rationale and `README.md`
for usage. The two plist files above stay in this repo as the
hand-written reference `arty-deploy.yml`'s template is generated from —
they're no longer how a real deploy actually installs the LaunchAgent.

## Runtime constants

`TEST_DWELL_MIN`, `TEST_DWELL_MAX`, `TEST_TRANSITION_DURATION` are module-level constants in `player.py`. Not in the config file by design — testing knobs, not operator settings.

## Dependencies

```
pip install pygame flask
```

No other display libraries. pygame handles fullscreen, rendering, and pixel blending.

## Version History

| Version | Date | Changes |
|---|---|---|
| 1.0 | 2026-09-10 | Initial version tracking for this file; added `~/development/dev-practices/branching.md` and `doc-conventions.md` imports so this project follows the same branching/merge and living-doc discipline as the rest of the ecosystem. |
| 1.1 | 2026-09-10 | Made ArtyPlayer give up the screen without needing network/SSH access: Esc now instantly releases/reclaims the screen locally (no longer a full stop) instead of calling `_stop_event.set()`; replaced exclusive `pygame.FULLSCREEN` with a borderless desktop-sized window to stop SDL from renegotiating the HDMI mode on every start; added a resolution sanity check (`~/arty/display_state.json` + a known no-EDID-fallback-size list) that refuses to present a suspect mode fullscreen. `screen_released`/`display_suspect` exposed via `GET /status`. |
| 1.2 | 2026-09-10 | Fixed two issues found by testing 1.1 live on bordeaux: (1) the borderless window never hid the menu bar/Dock, so it visibly "ran in a window" instead of looking fullscreen — now promotes to true immersive fullscreen via `pygame._sdl2.video.Window.set_fullscreen(desktop=True)`, which still avoids the HDMI-renegotiating mode-switch; (2) the resolution sanity check validated against a windowed `set_mode()` surface's `get_size()`, which macOS legitimately clamps short of the real desktop height once any other window has existed in the process — every Esc reclaim was falsely flagged as a wrong resolution. Now validates against `get_desktop_sizes()`, queried before any window exists, which stayed correct throughout direct testing. Also added Left/Right arrow-key navigation (`previous_image()`/`_retreat()`/`_peek_prev()` alongside the existing next-image machinery), symmetric with the `/next` API but local-keyboard only for now. |
| 1.3 | 2026-09-10 | `--start-paused` now means "don't claim the screen at launch" instead of "claim it fullscreen but freeze on the first image" — `run()` checks `is_paused` before `_create_display_surface()` and goes straight to the small released window if so (see Key design decisions). Added `request_reclaim()`/`_reclaim_requested` so `POST /start` can bring the screen back remotely, not just the local Esc key — `resume()` and `/start`'s `"playing"` branch both call it. Brought `com.arty.player.bordeaux.plist` into the repo (previously untracked, host-only) and updated both plists' comments to match the new `--start-paused` behavior; reinstalled the LaunchAgent on bordeaux. |
| 1.4 | 2026-09-10 | (Retroactive entry — shipped same day without a version bump.) Fixed two bugs found live: Paul paused, changed the Mac's display resolution, then unpaused — the artwork came back oversized. (1) `_try_reclaim()` only re-rendered the current image at the current resolution on the very first reclaim (`current_rel is None`); every later reclaim reused a surface sized for the old resolution. Now always reloads/rescales on a successful reclaim. (2) The resolution check treated *any* deviation from the last-recorded resolution as suspect and refused to go fullscreen; now only a known SDL no-EDID fallback size does that, and any other change is logged and adopted — `~/arty/display_state.json` is informational, not a gate. |
| 1.5 | 2026-09-10 | Fixed auto-advance silently stalling: unpausing (reclaiming the screen) worked and manual next/previous/Esc kept working, but the dwell timer never fired on its own — confirmed in the log as 45+ minutes with *zero* "(auto)" transitions, all manual. Best diagnosis: moving off exclusive `pygame.FULLSCREEN` to `set_fullscreen(desktop=True)` (1.2) put the window in a normal macOS Space, which unlike exclusive fullscreen isn't exempt from having its timers throttled (App Nap / window-occlusion suspension) once it's not the frontmost/visible window. Added `_start_caffeinate()`/`_stop_caffeinate()`, bracketing a bare `caffeinate -d -i -s` subprocess around exactly the "actually presenting fullscreen" periods (started on a successful `set_fullscreen(desktop=True)`, stopped in `_release_screen()` and on shutdown) — no new dependency, ships with macOS. Not yet confirmed fixed over an extended real-world idle period; ask Paul to check after leaving it alone for a while. |
| 1.6 | 2026-09-11 | Fixed a bug reported from `ha-bordeaux`'s presence automation work: when `POST /stop` (or an OS signal) stopped the player, the screen was never actually released — connecting via Screen Share showed the last artwork frame frozen in place, even though the player had genuinely stopped. Esc already released the screen correctly by calling `_release_screen()`, whose load-bearing step is `self._sdl_window.set_windowed()` — demoting out of SDL's "fullscreen desktop" Space *before* anything else happens (see that method's docstring and the 1.1/1.2 entries above on why this matters on macOS). `run()`'s shutdown path in the `finally` block skipped that entirely and called `pygame.quit()` directly, destroying the window while it was still occupying its own fullscreen Space instead of being cleanly handed back first. Fixed by calling `self._release_screen(screen)` in `finally` before `pygame.quit()`, reusing the exact same proven-correct path Esc uses rather than a new one-off fix. Verified live on bordeaux: restarted the LaunchAgent to load the fix, called `POST /start` then `POST /stop` via the real API, and confirmed the log now shows `Screen released (window shrunk to 480x160, playback paused)` firing during the stop sequence — the same line Esc produces — immediately before `ArtyPlayer shutdown complete`, where before this fix that line never appeared on a `/stop`. Could not visually confirm the Screen Share view itself (no tooling for that here); Paul should double-check next time he connects via Screen Share after an automation-triggered stop. |
| 1.7 | 2026-09-11 | Documentation-only: noted that deployment to bordeaux (or any future target) now lives in the `ansible` repo's `arty-deploy.yml`, not here — added a pointer under "launchd service" so a future reader doesn't go looking for a deploy script inside this repo. `com.arty.player.plist`/`com.arty.player.bordeaux.plist` stay here as the hand-written reference `arty-deploy.yml`'s Jinja template is generated from; they're no longer how a real deploy installs the LaunchAgent. No code changes. |
| 1.8 | 2026-09-11 | Fixed `arty_server.py`'s catch-all `@app.errorhandler(Exception)` rewriting every Flask/Werkzeug `HTTPException` (404 Not Found, 405 Method Not Allowed, etc.) into an `HTTP 500` instead of passing the real status code through — present since the very first commit (`f7e48cb`), but unnoticed until Arty Picker started hitting routes not yet deployed to a given target. Confirmed live by Paul: `curl http://192.168.55.9:5757/active` (a route bordeaux didn't have yet) came back `500` with a "404 Not Found" message wrapped inside it, instead of a real `404`. Fixed by checking `isinstance(exc, HTTPException)` first and returning `exc.code`/`exc.description` unchanged for those; only a genuinely unhandled exception still logs (with traceback) and returns `500`. Verified locally against all four cases: an unknown route now returns real `404`; a wrong HTTP method returns real `405`; a genuine unhandled exception (forced via a bad `POST /config` value) still returns `500` with the traceback still logged server-side; and a normal `200` route is unaffected. Unrelated to the display-files-api or SIGTERM-hang branches — a separate, independent fix. |
| 1.9 | 2026-09-11 | Fixed `arty_server.py`'s main-thread restart loop hanging on a SIGTERM/SIGINT received while the player was already stopped and waiting for `POST /start` — `_restart_requested.wait()` had no timeout, and `_handle_signal()` (in `player.py`) only sets flags on the `ArtyPlayer` instance, with no way to also wake that Event, so nothing would ever return from the wait. Reproduced live: `POST /stop`, then a plain `kill <pid>` — the process kept running until a `kill -9`. Fixed by polling `_restart_requested.wait(timeout=0.5)` in a loop that also checks `_player.shutdown_requested` on each wake, so a signal received in that state now exits within ~0.5s instead of hanging indefinitely; the normal `POST /start` path is unaffected (still wakes immediately when the Event is set). Verified locally: (1) the original repro now exits cleanly and promptly after `kill -TERM`; (2) SIGTERM while actively presenting still works as before; (3) a normal `/stop` → `/start` restart cycle still works. Not yet re-verified on bordeaux specifically — worth confirming after the next LaunchAgent reload there, since this is exactly the code path a `launchctl stop`/restart exercises. |
| 2.0 | 2026-09-11 | Added the display-files REST API (`GET`/`PUT`/`POST`/`DELETE /display-files/<id>`, `GET`/`POST /active`) so Arty Picker can create, update, and remotely activate named, curated artwork/settings bundles instead of always showing the full `~/arty/processed/` catalog. Stored as `<id>.json` under `~/arty/playlists/`, matching Picker's fixed wire schema exactly (`_DISPLAY_FILE_SETTINGS_MAP` maps field names to artyplayer's internal config at the boundary, nowhere else). `_build_deck()` was refactored to take a `current_set: set[str]` directly rather than an `image_dir`, so a live activation reuses the exact same "unplayed first, then new, then rest" rebuild an added/removed image on disk already triggers, instead of a parallel implementation. Activating while actively presenting applies immediately (main-thread-only, via a `request_apply_display_file()` handoff mirroring the existing `request_reclaim()` pattern); activating while not presenting (stopped/paused/released/suspect) records a pending id, persisted to `~/arty/active_display_file.json` and promoted through `_load_current_and_preload()` — the hook already shared by every "starts presenting" transition — rather than a new polling mechanism. Found and fixed during implementation, before any live testing: macOS's default filesystem (APFS) is case-insensitive-but-preserving, so a naive `<id>.json` lookup would silently serve or delete the right file even for a wrong-case request, contradicting Picker's uppercase-exact-match convention — confirmed directly (`AB8C4189.json`/`ab8c4189.json` resolve to the same inode), then guarded by having `GET`/`DELETE` verify the loaded file's own `"id"` field against the requested id, and by using a plain `<file_id>` route converter rather than Flask's `<uuid:...>` (which normalizes to lowercase). Verified locally against a fake `~/arty` tree (schema validation, deck narrowing/widening, the startup active-display-file load path, live-apply while presenting vs. pending-while-not, and the full Flask route surface including the case-insensitivity guard) and then live on this machine's real `~/arty` tree against Picker's actual "Paul's Favorites" display file (147 real artworks): queued as pending while stopped, promoted to active with settings applied on `POST /start`, `playlist_total` correctly narrowed from 648 to 147, survived a real Esc screen-release. **Still not verified against bordeaux specifically** — the Process notes' full test sequence there (create via `PUT`, confirm via `GET`, activate while presenting and while stopped) is still worth running after the next deploy. |
| 2.1 | 2026-09-25 | Fixed Arty hanging a macOS Restart/Shut Down (Paul: frozen screen until Python was force-quit). macOS sends the app a quit Apple Event, SDL turns it into `pygame.QUIT`, and `player.py` only set `_stop_event`, not `_shutdown_requested`, so `arty_server.py`'s main loop logged "Player stopped; waiting for POST /start" and parked forever instead of exiting. `pygame.QUIT` now sets `_shutdown_requested` too (same path as SIGTERM). Both LaunchAgent plists change `KeepAlive` from `true` to `{SuccessfulExit: false}` so the clean exit isn't relaunched mid-shutdown (crashes still restart). Verified on a scratch instance (own `HOME`, port 5799): the quit event now makes the process exit in ~1s; before the fix it stayed alive, reproduced on the M5. Matching change in `ansible/templates/com.arty.player.plist.j2`. Not deployed. |
| 2.2 | 2026-09-25 | Follow-up to 2.1 after a real M5 Restart still hung: Arty had been stopped (`POST /stop`), so `run()` had returned and `pygame.quit()` had run, leaving nothing to receive macOS's quit Apple Event ("Python failed to quit and is not responding"). `arty_server.py`'s stopped-and-waiting loop now keeps a windowless SDL video subsystem up and polls for `pygame.QUIT` (`_quit_event_pending()`), then calls the new `ArtyPlayer.request_shutdown()` (also used by the in-run QUIT handler). Verified on a scratch instance: `POST /stop` then the quit event exits in ~1s; `/stop` then `/start` still plays; SIGTERM still exits. |
