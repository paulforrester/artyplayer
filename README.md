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

# Start pre-warmed but paused -- useful for HA / launchd. As of 2026-09-10
# this does NOT claim the screen at all: it starts in the same small
# released window Esc produces, not a fullscreen window frozen on the
# first image. Press Esc locally, or POST /start, to begin.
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

Send **SIGTERM / SIGINT** to stop cleanly.

### Getting the screen back locally (no network/SSH needed)

Press **Esc** on the keyboard attached to the Mac. This is handled directly
in player.py's pygame event loop, so it works without the Flask API or
launchd — useful when you're standing at the machine, the network is down,
or you're debugging a display/HDMI issue and don't want arty in the way.

Esc instantly shrinks the fullscreen window to a small "paused" window and
stops drawing artwork — no confirmation dialog, no round-trip to `/stop`.
Press Esc again (click the small window first to give it keyboard focus) to
give the screen back to ArtyPlayer. Unlike `/stop`, this never tears down
and reinitialises the SDL video subsystem, so it can't be affected by the
fullscreen-mode-renegotiation issue described below.

This is a *local* toggle only — it doesn't touch player/API state (`/status`
reports it separately as `screen_released`) and it doesn't stop the process
or affect the LaunchAgent. To actually stop ArtyPlayer, use `/stop` or
`launchctl unload` as documented above.

### Local keyboard navigation

| Key | Effect |
|-----|--------|
| **Esc** | Release/reclaim the screen — see above |
| **→ (Right arrow)** | Skip to the next image immediately (same as `POST /next`) |
| **← (Left arrow)** | Go back to the previous image immediately |

Like Esc, these are handled directly in the pygame event loop — no Flask
API needed. Both work while paused (the player holds on the newly-shown
image rather than resuming). Left/right walk the *current* shuffled
playlist order forwards/backwards — going left never reshuffles or picks a
new random image, it's genuinely "the one before this." There's no
`POST /previous` API endpoint (yet); `previous_image()` exists on
`ArtyPlayer` if that's ever wanted.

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
  "uptime_seconds": 3847,
  "screen_released": false,
  "display_suspect": false
}
```

`state` is `"playing"`, `"paused"`, or `"stopped"`.

`screen_released` is `true` while someone has pressed **Esc** locally to hand
the screen back (see "Getting the screen back locally" above) — independent
of `state`, since it's a keyboard-only toggle that doesn't go through
`/pause` or `/stop`.

`display_suspect` is `true` when the last display mode pygame reported
looked wrong (a known SDL no-EDID fallback resolution, or a mismatch against
the previously trusted resolution) and ArtyPlayer refused to go fullscreen
with it — see "Display resolution safeguard" below.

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
| `~/arty/display_state.json` | Last known-good display resolution (auto-saved) |
| `~/arty/player.log` | Rotating log, 5 MB × 3 backups |
| `~/arty/launchd.log` | stdout/stderr from launchd service |

## Architecture

`ArtyPlayer` owns the pygame display loop — `run()` blocks until stopped. `arty_server.py` runs `run()` on the main thread (required on macOS — Cocoa aborts if SDL2 creates its window off the main thread) and serves Flask on a background thread instead, looping to call `run()` again after each `/stop` until the process is asked to exit. All public control methods (`pause()`, `resume()`, `stop()`, `next_image()`, `previous_image()`) are thread-safe.

Shuffle deck: every image is shown before any repeats. The deck reshuffles at the boundary, ensuring the first image of the new cycle never repeats the last. State is persisted after every advance so a restart picks up where it left off. If images are added or removed, unplayed images from the interrupted cycle are carried forward.

### Desktop-fullscreen window instead of exclusive fullscreen

`player.py` opens a plain window (`pygame.NOFRAME`) sized to the current
desktop resolution, then promotes it to SDL's "fullscreen desktop" mode
(`pygame._sdl2.video.Window.set_fullscreen(desktop=True)`) rather than
using exclusive `pygame.FULLSCREEN`. Visually this still looks fully
immersive — menu bar and Dock hidden, same as exclusive fullscreen — but
it resizes the window to the display's *current* mode instead of calling
`SDL_SetWindowDisplayMode` to switch the actual video mode. It's that
mode-switch call, not "being fullscreen" per se, that makes SDL
renegotiate the actual HDMI display mode every time it's entered; on an
external TV that renegotiation is exactly what caused two consecutive,
code-unchanged restarts to log different resolutions (1920×1080, then a
1280×1024 no-EDID fallback).

### Display resolution safeguard

ArtyPlayer doesn't blindly trust whatever resolution the display reports,
but it also doesn't fight a resolution *you* actually chose. Each time the
window is (re)created — at startup and when reclaiming the screen after
Esc — `pygame.display.get_desktop_sizes()` is checked, *before any window
is created*, against a short list of resolutions SDL/the video driver are
known to fall back to when they can't read the display's EDID (1280×1024,
1024×768, 800×600, 640×480). Only one of those refuses to go fullscreen:
ArtyPlayer logs it clearly and shows a small diagnostic window instead,
staying paused — press Esc or `POST /start` to retry once the HDMI link
looks right. This keeps a real display problem from being masked (or
mimicked) by arty presenting a guessed, possibly-wrong mode.

Any *other* change from the last-recorded resolution (e.g. you changed
the Mac's resolution or HiDPI scaling in System Settings while the screen
was released) is just logged and adopted — `~/arty/display_state.json` is
informational only, not a gate. Reclaiming the screen always re-renders
the current artwork at whatever size was just detected, so it won't come
back oversized/undersized after a resolution change made while paused.

The check deliberately uses `get_desktop_sizes()` rather than a windowed
surface's own `get_size()`: macOS clamps a plain (non-fullscreen) window
requested at the full desktop height short of the real resolution once
any other window has existed earlier in the process (confirmed directly:
a second `set_mode()` call for a 3840×2160 desktop came back 3840×2107,
a ~53px "menu bar" shortfall) — which happens on every Esc reclaim, since
`_release_screen()` creates a small window first. That shortfall
self-corrects the instant fullscreen-desktop mode is (re)entered, so an
earlier version of this check flagged every reclaim as a wrong
resolution even though the display never changed.

### Keeping the auto-advance timer from stalling

Moving off exclusive `pygame.FULLSCREEN` (see above) put ArtyPlayer's
window in a normal "fullscreen desktop" macOS Space rather than the
specially-exempted exclusive-fullscreen mode. A normal Space's window can
have its timers throttled by macOS (App Nap / window-occlusion
suspension) once it isn't the frontmost/visible window — confirmed live:
over 45+ minutes of real use, every logged image transition was a manual
Esc/next/previous, never an automatic dwell-timeout one, including a
12-minute stretch with a 23-second dwell time that only ended when a key
was pressed.

To fix this, ArtyPlayer holds a `caffeinate -d -i -s` subprocess for as
long as (and only as long as) it's actually presenting artwork fullscreen
— started the moment it goes fullscreen, stopped the moment the screen is
released (Esc, or paused via the API). No new dependency; `caffeinate`
ships with macOS. This also means the display won't sleep while arty is
actually showing something, but can sleep normally once the screen is
released — consistent with the rest of this project's give-the-screen-back
philosophy.
