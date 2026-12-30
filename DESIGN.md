# COD — Design & Implementation

COD is a single aiohttp server (`server.py`) running on the comma device,
serving a comma-API-compatible REST surface plus a prebuilt Svelte 5 SPA from
`static/`. It binds port 80 directly (`setup_service.sh` grants
`cap_net_bind_service` to the venv Python) and is advertised over mDNS as
`catpilot.local`. Routes are read from `/data/media/0/realdata` and
everything works offline. Three things reach the network: update checks,
map-tile downloads, and address lookup — each drive's start and end
position is sent to nominatim.openstreetmap.org to label the route. The
lookup is on by default and can be turned off in Settings (see below).
Separately, the browser showing the UI loads the basemap behind route maps
from OpenStreetMap's tile server, or from AMap when that source is chosen
in the Tiles panel; the device is not involved. OSM's light tiles are
darkened with a CSS filter (`map-tiles-dark` in `app.css`).

The API is shaped like comma's cloud API (`/v1/...`) so the frontend — and
any tooling written against connect — works against local data. Only
endpoints COD can answer from local data exist; comma-cloud-only ones
(prime, firehose, unpair, …) are not stubbed and return a JSON 404. `API.md`
documents the main endpoints.

## Project structure

```
connect-on-device/
├── server.py               # aiohttp entry point, route table, lifecycle
├── route_store.py          # Route discovery, metadata cache, enrichment
├── route_helpers.py        # Derived route data (bookmarks, engagement)
├── log_parser.py           # qlog/rlog parsing: metadata, coords, events,
│                           #   frame times, bookmark epochs
├── storage_management.py   # Disk reclaim phases + cache cleanups
├── screenshot_worker.py    # Offroad extraction of onroad screen-capture taps
├── clips.py                # Dashcam clip queue, sidecars, encode worker
├── render_clip_headless.py # Headless HUD renderer (clip + screenshot modes)
├── tile_manager.py         # Offline OSM tile manifest, download (sha256, atomic swap), delete
├── requirements_check.py   # Which requirements.txt entries the venv lacks
├── payload_install.py      # Offline install of those from a release's wheels
├── health.py               # Startup + periodic self-checks
├── handlers/               # REST API handlers
│   ├── middleware.py       # CORS + onroad safety guard
│   ├── routes.py           # Route CRUD, enrichment, bookmarks
│   ├── media.py            # Video streaming, frame extraction, frame_times
│   ├── hud.py              # HUD prerender/progress/video
│   ├── screenshots.py      # Captures list/serve/delete, by-time matching
│   ├── clips.py            # Clip create/list/serve/delete
│   ├── signals.py          # CAN/cereal signal browser
│   ├── updates.py          # Channel-aware COD + plugins update flow
│   ├── software.py         # openpilot update lifecycle
│   ├── models.py           # Driving model management
│   ├── tiles.py            # OSM tile endpoints
│   ├── params.py           # Device params & toggles, dashboard settings tiles
│   └── ssh_keys.py         # SSH key management
├── frontend/               # Svelte 5 + Vite + Tailwind (source)
├── static/                 # Built frontend (gitignored; served by aiohttp)
├── tests/                  # pytest suite (isolated params via conftest)
├── make_release.sh         # Channel release tarball builder
├── deploy_dev.sh           # Build frontend + rsync to device + restart
└── setup_service.sh        # On-device service bootstrap (port 80, mDNS)
```

## Route store & enrichment

`route_store.py` scans `realdata` segment directories and keeps route
metadata in `.route_metadata.json` next to them. Enrichment is on-demand:
the route list shows a route whose log has not been parsed yet as pending
and scans it (`enrich_single_new()`: seg-0 qlog head for initData + first
GPS fix), and `ensure_enriched()` runs the full parse when a route is
opened. A metadata entry created before any parse (device-posted drive
stats, a note, a bookmark) does not count as parsed. Enrichment
rebuilds a route's metadata entry from the fresh log parse, so fields owned
by the user or background workers — `notes`, `bookmarks`, `drive_stats`,
`hud_capture_state`, `drive_bookmarks_imported` — and fields COD derives
afterwards (addresses, engagement, attempt stamps) are explicitly carried
over (`_preserve_user_fields`). Anything added to worker/user state must be
listed there or enrichment will eat it.

Saves are serialised and atomic (temp file, fsync, rename). A metadata file
that cannot be read is moved aside, never overwritten.

Start and end addresses come from reverse geocoding against Nominatim.
Every lookup goes through one gate, `RouteStore._lookup_address`, which the
"Look Up Route Addresses Online" toggle (`CodReverseGeocode` on
`/v1/toggles`) switches off; a test fails if any other code reaches
Nominatim. While it is off no request is made and no retry stamp is
written, so routes get their addresses soon after it is turned back on;
addresses already stored keep being shown. The setting lives in the
`settings` object of `.route_metadata.json`, not in openpilot's params
directory, where `Params::clearAll` deletes every unregistered key.

`create_time` is the epoch of the route's **first GPS fix**, not the true
route start — anything needing exact wall-clock times must convert
mono→wall against a GPS reference itself (see frame times and bookmark
epochs in `log_parser.py`).

## Timebase: frame-exact video ↔ log alignment

The muxed HEVC streams are fixed 20 fps, so video-time → frame-index is
exact by construction. `log_parser.extract_frame_times()` maps each encoded
frame to a wall-clock epoch via `narrowRoadEncodeIdx` → frameId →
`narrowRoadCameraState.timestampSof`, converted mono→wall with the segment's GPS
fix. The player, scrubber, and HUD overlays all share this timebase; no fps
assumptions anywhere else.

## HUD rendering

`render_clip_headless.py` wraps catpilot's `openpilot/tools/clip/run.py clip()`.
Since openpilot v1.0 the UI draws on the CPU through `raylib_nb`; COD selects its
`headless` backend (`RAYLIB_BACKEND=headless`, set before any UI import; on AGNOS
the default `comma` backend would open the display), so the render needs no GPU,
no EGL, no patched raylib and no DRM master, and the live UI keeps running.
openpilot's `gui_app` encodes the video itself (`setup_env` sets `RECORD=1`, so
COD must not run a second encoder on the same file). COD's
`ui.post_end_drawing` hook only writes the live preview JPEG and progress
status, reading the finished frame with `gui_app.screen_frame()` (an RGBA view,
rows bottom-up, overwritten by the next frame, so COD flips and copies it); plugin
UI overlays are loaded from an allow-list of hooks so rendered video matches what
the driver saw. `--screenshot-at <sec>` is the single-frame mode: replay a ~3 s
window, PNG-export the CPU frame at the target index, no ffmpeg, no burned-in
clip overlays. The plugin bus is replayed from the rlog's `pluginBusLog`
(`PluginSub` is patched); catpilot's `plugin_bus` imports pyzmq, which v1.0 no
longer ships, so `requirements.txt` pins it (installed by the boot-time check).

The recorder writes to a `.partial.mp4` that is renamed to the cache path
only on success, so a cached render is always a finished file. One render
runs at a time across all routes, and it is stopped if the car goes onroad.

## Screen-capture extraction

Onroad taps of the screen_capture plugin publish only a bookmark; COD's
`screenshot_worker.py` produces the PNGs afterwards — offroad-only cycles,
latest-route-only qlog scans, serial single-frame renders, exact tap epochs,
drive-local filenames, and per-tap state in route metadata
(`hud_capture_state`). The full contract — including why the onroad path
must never touch GPU or disk — is documented in the plugins repo:
`plugins/screen_capture/DESIGN.md`.

## Dashcam clips

`clips.py` exports a window (<= 2 min) of a drive as a hardware-transcoded
H.264 MP4 in `cod_clips`. The per-clip JSON sidecar is the source of truth:
the queue and every status (`queued`, `encoding`, `ready`, `error`) are
rebuilt from sidecars, never from memory. Going onroad SIGKILLs a running
encode and requeues it for the next offroad period. `cod_clips` is never
reclaimed by storage management; only the user deletes clips.

## Onroad safety guard

`handlers/middleware.py` refuses (HTTP 409) requests that could affect a
moving car — reboot/poweroff, software/model/plugin changes, map-tile
changes, HUD prerender, clips, screenshots — and reads that cost seconds of
CPU or stream large files (log parsing, ffmpeg muxing, downloads), whenever
openpilot reports the car onroad. Onroad means the
`IsOffroad` param is present and not `1`; `IsOnroad` is only the fallback
for bases that predate the single param. The guard matches the route's
pattern, not the request path, so an encoded route name cannot slip past it.
Toggles the stock settings UI greys out while driving or engaged are refused
onroad in `handlers/params.py` (`ONROAD_LOCKED_TOGGLES`). `/connectdata/`
serves files that already exist, but refuses to generate a missing
`coords.json`, `events.json` or `sprite.jpg` (a log parse or an ffmpeg run)
until the car is parked. Work already running stops as well: clip encodes,
HUD renders, screenshot renders and MJPEG streams end when the car goes
onroad. The UI hides these controls too, but the middleware is the
enforcement: a page opened while parked goes stale, and the API is reachable
directly. COD shall never affect a moving car.

## Storage management

`storage_management.run_cleanup()` runs every 5 minutes and reclaims disk
in phases: recycle bin first, then normal routes oldest-first when free
space drops below the phase 1 line, COD-saved routes only below the
emergency line.

Both lines sit above the point where openpilot's own deleter starts, which
is max(5 GiB, 10 % of the disk): phase 1 at max(20 GiB, that + 10 GiB),
emergency at max(10 GiB, that + 3 GiB). The deleter removes the oldest
segments whatever COD thinks of them, so COD has to reclaim first or its
rules never apply — with fixed 20/10 GB lines, a 1 TB disk sat at the
deleter's 10 % and saved routes were deleted as soon as they were the
oldest. The margins cover what recording consumes between two passes
(about 1.1 GiB). This holds only while COD is running.

Route reclaim runs whether or not the car is driving — a long drive can
fill the disk, and openpilot's own deleter knows nothing about COD-saved
routes — but the route being recorded is never deleted. Routes with
bookmarks sort last among normal candidates so tap footage survives until
the screenshot worker has extracted it.

The `user.preserve` xattr is set by loggerd on the segment being written
when a `userBookmark` arrives (one per screen_capture tap) and by COD on a
clip's source segments. COD follows openpilot's deleter here: only the
routes holding the newest five such segments are skipped; an older tapped
route is an ordinary candidate. Recycle-bin routes past their 7-day grace
are purged regardless.

Caches (HUD renders, media, screenshots) have their own size caps; those
sweeps wait for an offroad pass, since nothing fills the caches while
driving.

## Boot-time requirements

`setup_service.sh` runs `requirements_check.py` at every boot; pip (and the
rootfs remount) runs only when something in `requirements.txt` is unmet. The
first boot of a catpilot release must not depend on Wi-Fi, so a release
branch ships the wheels in the openpilot tree:
`/data/openpilot/payload/wheels/*.whl`, with their sha256 under `wheels` in
`payload/manifest.json`. `payload_install.py` puts only the wheels whose
sha256 matches into a temporary directory and installs the unmet requirements
from it with `pip --no-index --find-links`; if pip rejects the whole set
(one wheel missing or unusable), it retries them one by one. The network pip
runs only for what is still unmet, and fetches only that. Without a
`payload/` directory (`dev`, PC checkouts) boot behaves as if this did not
exist. A COD self-update installs new pins from the network as before.

## Updates & releases

COD self-updates from GitHub releases, **channel-aware**: the checker lists
releases and picks the highest version on the local VERSION's channel, the
part before the date: `X.Y` or `X.Y.Z`, compared as a whole name, so `1.0`
and `1.0.1` never update into each other (bootstrap `vX.Y[.Z]` sorts below
every rolling `vX.Y[.Z]-YYYY.MM.DD`, rolling releases sort by date) — never the globally latest release, which
may target a different catpilot base — and offers it only when it is
strictly newer than VERSION. Before a release is swapped in, its
`requirements.txt` is checked with `requirements_check.py` and anything
unmet is installed with the pip invocation `setup_service.sh` uses at boot;
if pip fails, the update is abandoned and the installed version stays.
Plugins update by git against the branch matching catpilot's.
`make_release.sh [--rolling]` builds the release tarball from git-tracked
sources plus a fresh frontend build, in the single-directory layout that
both `first_boot_setup.sh` and the self-update apply path expect. The full
cross-repo process lives in the plugins repo: `docs/RELEASE_PROCESS.md`.

## Development

```bash
# Backend against a local data dir (dev default port differs from device)
python server.py --data-dir ~/driving_data/data --port 8082

# Frontend with hot reload (proxies API to :8082)
cd frontend && npm install && npm run dev

# Tests — sandboxed, see below
python -m pytest tests/

# Deploy working tree to a device (builds frontend, rsyncs, restarts)
./deploy_dev.sh [host]
```

The suite runs in a sandbox (`tests/guard.py`, a Python audit hook): a test
that opens a non-loopback connection, resolves a remote name, changes a file
outside the temp dir (or anything in the checkout) or spawns curl, sudo, pip
and the like fails, even if the code under test swallowed the error. Device
params and the directories updates and plugin installs write to point at tmp.
It matters because COD updates itself from GitHub: an unmocked update test
could unpack a published release over the checkout or the live install. Child
processes are not covered by the hook; they get git restricted to local
remotes, pip without an index and a dead HTTP proxy.

A pre-push hook runs the full test suite. `deploy_dev.sh` syncs the working
tree (dev iteration); releases are always built from committed sources via
`make_release.sh`.
