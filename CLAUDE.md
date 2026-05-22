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
python3 player.py --test    # 5–10s dwell, 1s transition
python3 player.py           # normal timing (3–5 min dwell)
```

`--test` is the right flag for any work that requires watching transitions cycle.

## Key design decisions

- **`ArtyPlayer` is a class, not a script** — `run()` is a blocking loop. `pause()`, `resume()`, `stop()` are thread-safe. This is intentional: a future HTTP API will import and drive the class from a separate thread.
- **Preloading** — a daemon background thread loads the next image while the current one is displayed. The main thread waits up to 10s before falling back to synchronous load.
- **State file** stores the full shuffled playlist + current index + a snapshot of filenames. On restart: if the snapshot matches, resume exactly. If images were added/removed, rebuild with unplayed images first.
- **No `.convert()`** on image load — deferred to avoid SDL thread-safety issues on macOS.

## What's next (not yet built)

- Additional transition types beyond crossfade
- HTTP API server to control the player remotely

## Runtime constants (fast mode)

`TEST_DWELL_MIN`, `TEST_DWELL_MAX`, `TEST_TRANSITION_DURATION` are module-level constants in `player.py`. Adjust them there if needed; they are not in the config file by design (testing knob, not an operator setting).

## Dependencies

```
pip install pygame
```

No other display libraries. pygame handles fullscreen, rendering, and pixel blending.
