# artyplayer

Fullscreen artwork slideshow for a 4K TV (3840×2160) connected via HDMI to a Mac Mini.

Loads processed artwork images from `~/arty/processed/`, displays them one at a time with configurable transitions, and shuffles through the full collection before repeating.

## Dependencies

```
pip install pygame
```

## Running

```bash
# Normal mode — 3–5 minute dwell per image
python3 player.py

# Fast mode — 5–10 second dwell, useful for testing
python3 player.py --test

# Cycle through both transition types for visual evaluation, then exit
python3 player.py --demo

# Custom config location
python3 player.py --config /path/to/player_config.json
```

Press **Escape** or send **SIGTERM / SIGINT** to stop cleanly.

## Configuration

On first run, `~/arty/player_config.json` is created with defaults:

| Key | Default | Description |
|-----|---------|-------------|
| `image_directory` | `~/arty/processed` | Where to scan for images |
| `state_file` | `~/arty/player_state.json` | Shuffle deck persistence |
| `transition` | `crossfade` | Between-image transition: `crossfade` or `fade_to_black` |
| `transition_duration_seconds` | `4.0` | Transition length in seconds |
| `dwell_time_min_seconds` | `180` | Min time per image |
| `dwell_time_max_seconds` | `300` | Max time per image |

### Transitions

| Value | Effect |
|-------|--------|
| `crossfade` | Direct alpha blend from current to next image |
| `fade_to_black` | Current fades to black, next fades in from black |

## Files

| Path | Purpose |
|------|---------|
| `~/arty/processed/` | Source images (read-only, separate project) |
| `~/arty/player_config.json` | Runtime config (auto-created) |
| `~/arty/player_state.json` | Shuffle position (auto-saved) |
| `~/arty/player.log` | Rotating log, 5 MB × 3 backups |

## Architecture

`player.py` exposes an `ArtyPlayer` class intended to be controlled by a future HTTP API. The `run()` method blocks and owns the pygame display loop. `pause()`, `resume()`, and `stop()` are thread-safe.

Shuffle deck behaviour: every image is shown before any repeats. The deck is reshuffled at the boundary, ensuring the first image of the new cycle is never the same as the last of the previous one. State is persisted after every advance so a restart picks up where it left off. If images are added or removed, unplayed images from the interrupted cycle are carried forward.
