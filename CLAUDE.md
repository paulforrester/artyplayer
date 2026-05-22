# artyplayer — Claude Code guide

## Project layout

```
player.py          # ArtyPlayer class + __main__ entry point
~/arty/processed/  # Source images — READ ONLY, separate project, do not modify
~/arty/            # Runtime files (config, state, log) — outside the repo
```

Images live one level deep under artist subdirectories:
`~/arty/processed/<artist_name>/<title_id>.jpg`

`_scan_images()` uses `Path.rglob` (not the non-recursive scan the spec describes) because there are no images at the top level.

## Running for development

```bash
python3 player.py --test    # 5–10s dwell, 2s transition — fast cycling
python3 player.py --demo    # cycles both transitions, 3 images each, then exits
python3 player.py           # normal timing (3–5 min dwell, 4s transition)
```

Use `--test` for any work that just needs to confirm the loop runs. Use `--demo` to visually evaluate a specific transition.

## Transitions

Two between-image transitions are implemented:

| Config value | Method | Notes |
|---|---|---|
| `crossfade` | `_crossfade` | Direct alpha blend at 30 fps |
| `fade_to_black` | `_fade_to_black` | Symmetric fade out/in through black at 30 fps |

All dispatch goes through `_do_transition()`. Default duration is 4.0 s (2 s per phase for fade_to_black).

## Key design decisions

- **`ArtyPlayer` is a class, not a script** — `run()` is a blocking loop. `pause()`, `resume()`, `stop()` are thread-safe. A future HTTP API will import and drive the class from a separate thread.
- **`vsync=1` on `set_mode()`** — synchronises frame flips with the display's vertical blank interval, eliminating tearing/scanline artefacts during transitions.
- **Preloading** — a daemon background thread loads the next image while the current one is displayed. The main thread waits up to 10s before falling back to synchronous load.
- **State file** stores the full shuffled playlist + current index + a snapshot of filenames. On restart: if the snapshot matches, resume exactly. If images were added/removed, rebuild with unplayed images first.
- **No `.convert()`** on image load — deferred to avoid SDL thread-safety issues on macOS.
- **Resume resets dwell timer** — `was_paused` flag in the run loop detects the paused→running transition and resets `dwell_start`.

## What's next (not yet built)

- HTTP API server to control the player remotely

## Runtime constants

`TEST_DWELL_MIN`, `TEST_DWELL_MAX`, `TEST_TRANSITION_DURATION` are module-level constants in `player.py`. Not in the config file by design — testing knobs, not operator settings.

## Dependencies

```
pip install pygame
```

No other display libraries. pygame handles fullscreen, rendering, and pixel blending.
