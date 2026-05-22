# artyplayer

Fullscreen artwork slideshow for a 4K TV (3840×2160) connected via HDMI to a Mac Mini, with an HTTP control API for Home Assistant and other local-network tools.

## Dependencies

```
pip install pygame flask
```

## Running

### Production (recommended)

`arty_server.py` is the main entry point. It runs the player in a background thread and serves the HTTP API on the main thread.

```bash
# Start player + API server
python3 arty_server.py

# Start pre-warmed but paused — useful for HA / launchd
python3 arty_server.py --start-paused

# Custom config location
python3 arty_server.py --config /path/to/player_config.json
```

### Player only (development / testing)

```bash
# Normal mode — 3–5 minute dwell per image
python3 player.py

# Fast mode — 5–10 second dwell, useful for testing
python3 player.py --test

# Cycle through both transition types for visual evaluation, then exit
python3 player.py --demo
```

Press **Escape** or send **SIGTERM / SIGINT** to stop cleanly.

## HTTP API

Base URL: `http://<mac-mini-ip>:5757`

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/status` | Current state, image, dwell remaining, playlist position |
| `POST` | `/start` | Start or resume playback |
| `POST` | `/stop` | Stop playback (player stays instantiated for fast restart) |
| `POST` | `/pause` | Freeze on current image |
| `POST` | `/next` | Skip to next image immediately (works while paused) |
| `POST` | `/config` | Update runtime config without restart |

### GET /status — example response

```json
{
  "state": "playing",
  "current_image": "the_milkmaid_12345.jpg",
  "current_image_path": "/Users/paulf/arty/processed/johannes_vermeer/the_milkmaid_12345.jpg",
  "transition": "crossfade",
  "dwell_remaining_seconds": 142.3,
  "playlist_position": 47,
  "playlist_total": 648,
  "uptime_seconds": 3847
}
```

`state` is `"playing"`, `"paused"`, or `"stopped"`.

### POST /config — updatable keys

```json
{
  "transition": "fade_to_black",
  "transition_duration_seconds": 3.0,
  "dwell_time_min_seconds": 120,
  "dwell_time_max_seconds": 240
}
```

Changes take effect immediately and are persisted to `player_config.json`.

### Error responses

All errors return HTTP 500:
```json
{ "status": "error", "message": "description" }
```

## Configuration

`~/arty/player_config.json` is created on first run with these defaults:

| Key | Default | Description |
|-----|---------|-------------|
| `image_directory` | `~/arty/processed` | Where to scan for images |
| `state_file` | `~/arty/player_state.json` | Shuffle deck persistence |
| `transition` | `crossfade` | Between-image transition: `crossfade` or `fade_to_black` |
| `transition_duration_seconds` | `4.0` | Transition length in seconds |
| `dwell_time_min_seconds` | `180` | Min time per image |
| `dwell_time_max_seconds` | `300` | Max time per image |
| `api_port` | `5757` | HTTP API port |

### Transitions

| Value | Effect |
|-------|--------|
| `crossfade` | Direct alpha blend from current to next image |
| `fade_to_black` | Current fades to black, next fades in from black |

## Running as a background service (launchd)

Install `com.arty.player.plist` to have arty start on login and restart on crash:

```bash
cp com.arty.player.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.arty.player.plist
```

Logs go to `~/arty/launchd.log`. Check status with `launchctl list | grep arty`.

## Files

| Path | Purpose |
|------|---------|
| `player.py` | `ArtyPlayer` class — display loop, transitions, deck |
| `arty_server.py` | Production entry point — player thread + Flask API |
| `com.arty.player.plist` | launchd agent for auto-start on login |
| `~/arty/processed/` | Source images (read-only, separate project) |
| `~/arty/player_config.json` | Runtime config (auto-created) |
| `~/arty/player_state.json` | Shuffle position (auto-saved) |
| `~/arty/player.log` | Rotating log, 5 MB × 3 backups |
| `~/arty/launchd.log` | stdout/stderr from launchd service |

## Architecture

`ArtyPlayer` owns the pygame display loop — `run()` blocks until stopped. `arty_server.py` runs `run()` in a daemon thread and serves Flask on the main thread. All public control methods (`pause()`, `resume()`, `stop()`, `next_image()`) are thread-safe.

Shuffle deck: every image is shown before any repeats. The deck reshuffles at the boundary, ensuring the first image of the new cycle never repeats the last. State is persisted after every advance so a restart picks up where it left off. If images are added or removed, unplayed images from the interrupted cycle are carried forward.
