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
python3 player.py --test    # 5–10s dwell, 1s transition — fast cycling
python3 player.py --demo    # cycles all three transitions, 3 images each, then exits
python3 player.py           # normal timing (3–5 min dwell)
```

Use `--test` for any work that just needs to confirm the loop runs. Use `--demo` when you need to visually evaluate a specific transition.

## Transitions

Three between-image transitions are implemented:

| Config value | Method | Notes |
|---|---|---|
| `crossfade` | `_crossfade` | Direct alpha blend, 30 fps |
| `fade_to_black` | `_fade_to_black` | Symmetric fade out/in through black, 30 fps |
| `ken_burns` | `_do_transition` → `_fade_to_black` | KB motion during dwell, fade_to_black between images |

`ken_burns_enabled: true` in config enables Ken Burns dwell animation independently of the between-image transition. All dispatch goes through `_do_transition()`.

Ken Burns: `_render_kb_frame(source, t, params)` crops a `screen_w/zoom × screen_h/zoom` subsurface from the original letterboxed surface and scales it up. Zoom range `[1.0, 1.08]`. Pan is normalised `[-1, 1]` with bounds clamped so the subsurface rect never exceeds the source surface. The source surface is never modified.

Non-KB dwell renders at 2 fps; KB dwell renders at 30 fps.

## Key design decisions

- **`ArtyPlayer` is a class, not a script** — `run()` is a blocking loop. `pause()`, `resume()`, `stop()` are thread-safe. A future HTTP API will import and drive the class from a separate thread.
- **Preloading** — a daemon background thread loads the next image while the current one is displayed. The main thread waits up to 10s before falling back to synchronous load.
- **KB source is `_current_surface`** — before the transition, if KB is active, the final KB frame is rendered and temporarily stored in `_current_surface` so `_crossfade`/`_fade_to_black` use it as the outgoing surface. After the transition, `_current_surface` is set to `incoming` (the raw base surface for the next image). KB rendering during the new dwell therefore always uses the clean base surface.
- **State file** stores the full shuffled playlist + current index + a snapshot of filenames. On restart: if the snapshot matches, resume exactly. If images were added/removed, rebuild with unplayed images first.
- **No `.convert()`** on image load — deferred to avoid SDL thread-safety issues on macOS.
- **Resume resets dwell timer** — `was_paused` flag in the run loop detects the paused→running transition and resets `dwell_start`.

## What's next (not yet built)

- HTTP API server to control the player remotely

## Runtime constants

`TEST_DWELL_MIN`, `TEST_DWELL_MAX`, `TEST_TRANSITION_DURATION`, `KB_MAX_ZOOM` are module-level constants in `player.py`. The test timing constants are not in the config file by design (testing knob, not an operator setting). `KB_MAX_ZOOM` (1.08) is also not configurable — the spec caps zoom at 8%.

## Dependencies

```
pip install pygame
```

No other display libraries. pygame handles fullscreen, rendering, and pixel blending.
