# artyplayer — Claude Code guide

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
python3 arty_server.py --start-paused   # pre-warm but don't begin playback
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

`arty_server.py` runs `run()` in a daemon thread and serves Flask on the main thread:

```
main thread     Flask (threaded=True) — handles concurrent API requests
daemon thread   ArtyPlayer.run() — blocks in the display loop
```

### Server-side locking

`_player_lock` (a `threading.Lock`) in `arty_server.py` protects the `_player` and `_player_thread` globals. All route handlers acquire it before touching either. `_get_state()` must be called with the lock held.

`ArtyPlayer` itself uses:
- `_pause_lock` — protects `_paused` flag
- `_preload_lock` — serialises preloader thread access to `_next_surface`
- `_force_next` — a `threading.Event` for immediate advance (checked before the pause gate, so `/next` works while paused)

### Player restart after /stop

`reset_for_restart()` clears `_stop_event`, `_force_next`, cached surfaces, dwell state, and `_paused` so `run()` can be called again on the same instance without re-instantiating.

### /next while paused

`_force_next` is read before the pause check inside `run()`. The transition executes even when paused, then `was_paused` is re-set so the player holds on the new image. Dwell timer resets properly on next resume.

## Transitions

Two between-image transitions are implemented:

| Config value | Method | Notes |
|---|---|---|
| `crossfade` | `_crossfade` | Direct alpha blend at 30 fps |
| `fade_to_black` | `_fade_to_black` | Symmetric fade out/in through black at 30 fps |

All dispatch goes through `_do_transition()`. Default duration is 4.0 s (2 s per phase for fade_to_black).

## Key design decisions

- **`vsync=1` on `set_mode()`** — synchronises frame flips with the display's vertical blank interval, eliminating tearing/scanline artefacts during transitions.
- **Preloading** — a daemon background thread loads the next image while the current one is displayed. The main thread waits up to 10s before falling back to synchronous load.
- **State file** stores the full shuffled playlist + current index + a snapshot of filenames. On restart: if the snapshot matches, resume exactly. If images were added/removed, rebuild with unplayed images first.
- **No `.convert()`** on image load — deferred to avoid SDL thread-safety issues on macOS.
- **Resume resets dwell timer** — `was_paused` flag in the run loop detects the paused→running transition and resets `dwell_start`.
- **`update_config()` persists immediately** — writes the full config JSON after applying any accepted keys, so a restart picks up the last runtime change.

## New player.py additions (added with HTTP API)

| Symbol | Purpose |
|---|---|
| `dwell_remaining` property | Seconds left on current image's dwell; 0 if not displaying |
| `playlist_position` property | 1-based current index in playlist |
| `playlist_total` property | Total images in current playlist |
| `next_image()` | Sets `_force_next` for immediate advance |
| `update_config(updates)` | Applies and persists a dict of runtime config changes |
| `reset_for_restart()` | Prepares a stopped player instance for re-run |
| `_peek_next(n)` | Returns relative path of the nth upcoming image without advancing |
| `_config_path` | Stored for `update_config()` to persist changes |
| `_dwell_start`, `_dwell_time` | Track current image's dwell for `dwell_remaining` |

## launchd service

`com.arty.player.plist` is a LaunchAgent that starts `arty_server.py --start-paused` on login and restarts on crash (ThrottleInterval 10s).

```bash
cp com.arty.player.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.arty.player.plist
```

Logs: `~/arty/launchd.log`. Python path in the plist must match `which python3`.

## Runtime constants

`TEST_DWELL_MIN`, `TEST_DWELL_MAX`, `TEST_TRANSITION_DURATION` are module-level constants in `player.py`. Not in the config file by design — testing knobs, not operator settings.

## Dependencies

```
pip install pygame flask
```

No other display libraries. pygame handles fullscreen, rendering, and pixel blending.
