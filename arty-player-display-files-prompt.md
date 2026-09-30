# Prompt for artyplayer CC agent: Display Files REST API

## Context

Read `artyplayer`'s `CLAUDE.md` in full before starting — this project has
several hard-won, non-obvious constraints (macOS/pygame main-thread rules,
the fullscreen-desktop-vs-exclusive-fullscreen distinction, the state-file
rebuild-on-image-set-change pattern) that this feature must respect, not
route around.

Today, `_scan_images()` rglobs every file under `~/arty/processed/` and
that's the whole playlist — there's no concept of a curated subset or
per-subset settings. We're introducing **display files**: named,
versioned bundles of "which artwork to show" + "how to show it" (dwell
time, transition), managed over HTTP so a separate curation tool (Arty
Picker, built independently, running on a different machine) can create,
update, and activate them remotely.

## Data model

**This schema is confirmed, not a guess** — it's a real file Arty Picker
already produces (trimmed for length):

```json
{
  "artworks": [
    "vincent_van_gogh/self_portrait_80607.jpg",
    "pierre_auguste_renoir/woman_at_the_piano_25825.jpg",
    "claude_monet/poppy_field_giverny_4783.jpg"
  ],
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

Notes on parsing this exactly as Picker writes it, since Picker is
already built and won't be changed to match artyplayer's internal naming
— map these field names to whatever artyplayer's internal config uses
*at the API boundary*, don't push artyplayer's internal names back onto
the wire format:

- **`id`** is a standard uppercase, hyphenated UUID string (Swift's
  `UUID().uuidString` format) — not lowercase, and the display file is
  saved to disk as `<id>.json` (matching the uploaded filename). Use that
  same `<id>.json` convention under `~/arty/playlists/` on this side.
- **`artworks`** entries are relative paths exactly matching the real
  on-disk folder structure under `~/arty/processed/` — lowercase,
  underscore-separated artist folder names, with accented characters
  preserved as-is (e.g. `édouard_manet/...`). Treat these as opaque
  strings to match byte-for-byte against the scan results — no
  case-folding, no re-formatting, no assumptions about "Title Case"
  artist names (an earlier placeholder example used `Claude Monet/...`,
  which was wrong — the real convention is `claude_monet/...`).
- **`settings`** field names are exactly `dwell_min_seconds`,
  `dwell_max_seconds`, `transition`, `transition_duration_seconds` —
  keep these names at the API boundary regardless of what the internal
  config calls the equivalent values.
- Key order in the JSON doesn't matter (Picker's output happens to be
  alphabetical, an artifact of Swift's `Codable`) — don't rely on it.

**Empty/no display file = show everything.** If `artworks` is empty, or
no display file has ever been created/activated, behavior is unchanged
from today: scan and show the full `~/arty/processed/` catalog with
default settings. This must remain the out-of-the-box behavior.

Store display files under `~/arty/playlists/` (one JSON file per display
file, keyed by UUID) — this directory already exists in our plans as
where these live on a target machine.

## Endpoints

All of this is reachable only over the internal WireGuard-connected
network between sites — no auth needed, consistent with how the rest of
this API already works. Add these to `arty_server.py`'s Flask app:

- **`GET /display-files`** — list all display files. Return a lightweight
  summary per entry (id, name, artwork count, updated_at) rather than
  full artwork lists, to keep the payload small.
- **`GET /display-files/<uuid>`** — full content of one display file.
  404 if unknown.
- **`PUT /display-files/<uuid>`** — idempotent create-or-replace. Body is
  a full display file; the `id` in the body should match the URL (reject
  or ignore a mismatch, your call, just be consistent). This is the
  primary write path Picker will use.
- **`POST /display-files/<uuid>`** — also accepted, targeting the same
  resource. Treat as equivalent to `PUT` (an alias) unless you find a
  good reason to differentiate — no need to invent divergent semantics
  here.
- **`DELETE /display-files/<uuid>`** — remove a display file. If it's
  currently active, refuse with a clear error (409) rather than silently
  falling back — the caller should activate something else first.
- **`GET /active`** — returns the currently active display file's id and
  name, *and* whether a different id is queued to become active once the
  player next actually presents (see activation semantics below) — e.g.
  `{"active_id": "...", "active_name": "...", "pending_id": "..." }`
  with `pending_id` null when there's nothing queued.
- **`POST /active`** — body `{"id": "<uuid>"}`. Sets the requested display
  file as active or pending, per the rules below.

## Activation semantics

- If the player is actively presenting (i.e. genuinely showing artwork —
  not paused, not screen-released, not stopped), apply the new display
  file **immediately**: rebuild the scan/shuffle pool to the new
  `artworks` list and apply the new settings via the existing config
  mechanism (`update_config()`), the same way an added/removed image
  already triggers a rebuild today. Reuse that pattern rather than
  writing a parallel one.
- If the player is not actively presenting (stopped, paused, or the
  screen is released), don't force a reclaim — just record the requested
  id as pending. It becomes the active display file the next time the
  player actually starts presenting again (a `/start` that leads to
  `"playing"`, a resume, or an Esc reclaim) — reuse whatever hook already
  fires in that transition rather than adding a new polling mechanism.
- Remember the hard platform constraint from the existing CLAUDE.md: any
  actual pygame/window manipulation must stay on the main thread. If
  applying a display file requires touching the display, route it through
  the existing `request_reclaim()`-style event handoff from the Flask
  thread — never call pygame APIs directly from a route handler.

## Edge cases

- **Referenced artwork that doesn't exist locally yet.** A display file
  might list artwork that hasn't been rsynced to this machine yet (that
  happens via a separate Ansible-driven deploy, out of scope here). Don't
  crash — log what's missing and build the shuffle pool from whatever
  subset is actually present, consistent with the "honest but incomplete
  beats silently wrong" principle already used elsewhere in this
  ecosystem. Re-scanning after artwork does show up should pick it up
  the same way any other image-set change does.
- **Malformed input** (bad UUID format, missing required fields,
  duplicate artwork entries) — reject with a clear 4xx, don't half-apply.
- **Case/formatting drift in artwork paths.** Since Picker sends exact
  on-disk relative paths, a path that doesn't match anything under
  `~/arty/processed/` byte-for-byte is either genuinely missing artwork
  (handle per the "referenced artwork that doesn't exist locally yet"
  case above) or a real bug — don't silently attempt fuzzy/case-insensitive
  matching to paper over a mismatch, since that would hide the kind of
  schema drift this section exists to prevent.
- **Deleting or overwriting the active display file's underlying artwork
  list out from under a running session** shouldn't be possible via these
  endpoints directly — activation is the only path that changes what's
  showing; `PUT`/`POST` update the stored file but don't implicitly
  reactivate it if it wasn't already active.

## Process notes

- Follow the two-tier branch discipline from `dev-practices/branching.md`
  — this is real feature work, so: branch, checkpoint commits, stop for
  Paul's explicit "Approved" before merging.
- Test live on bordeaux, the way past changes to this project have been —
  create a display file via `PUT`, confirm `GET /display-files` and
  `GET /display-files/<uuid>` reflect it, activate it while the player is
  actively presenting and confirm the swap happens without a full
  restart, then again while paused/stopped and confirm it only takes
  effect on the next reclaim/start rather than immediately.
- Update artyplayer's `CLAUDE.md` with the new endpoints, the display-file
  schema, and the activation semantics — following the existing
  version-history convention already used throughout that file, and the
  same level of "what broke, how it was found, how it was fixed" detail
  if anything non-obvious comes up during implementation, consistent with
  how the rest of this file is written.
