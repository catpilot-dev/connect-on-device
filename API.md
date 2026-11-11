# Connect on Device — API Reference

Base URL: `http://<device-ip>:8082`

All endpoints return JSON unless noted otherwise. Route names use `|` as separator in URLs (e.g., `dongleId|2026-02-20--10-47-46`).

---

## Auth

### `GET /v1/me/`
User profile. Returns static local user.

**Response:**
```json
{
  "id": "local",
  "email": "local@device",
  "prime": false,
  "username": "local"
}
```

### `POST /v2/auth/`
Auth token. Returns a dummy token for local use.

**Response:**
```json
{"access_token": "local-device-token"}
```

---

## Device

### `GET /v1/me/devices/`
List devices. Forces a route rescan.

**Response:** Array with one device object.

### `GET /v1.1/devices/{dongleId}/`
Single device info.

**Response:**
```json
{
  "dongle_id": "abc123",
  "device_type": "three",
  "agnos_version": "0.9.11",
  "is_paired": true,
  "is_owner": true,
  "prime": false
}
```

### `GET /v1.1/devices/{dongleId}/stats`
Driving statistics with engagement breakdown.

All distance fields are in **meters** (raw SI). Clients render in km or mi per the device's `IsMetric` preference.

Engagement is measured by GPS distance: `engaged_m` is the sum of cumulative distance traveled while `selfdriveState.enabled` was true, computed by interpolating the cached `coords.json` track at each engagement on/off transition. `total_m_with_engagement` is the sum of route distance across routes that had any engagement, providing the denominator for engaged %.

**Response:**
```json
{
  "all":  {"distance_m": 1989500, "minutes": 420, "routes": 15, "engaged_m": 1690000, "total_m_with_engagement": 1900000},
  "week": {"distance_m":  193100, "minutes":  45, "routes":  3, "engaged_m":  153900, "total_m_with_engagement":  176700}
}
```

### `GET /v1/devices/{dongleId}/location`
Last known GPS position from the most recent route with GPS data.

**Response:**
```json
{
  "dongle_id": "abc123",
  "lat": 31.2304,
  "lng": 121.4737,
  "time": 1740000000
}
```

### `GET /v1/storage`
Disk usage and route management stats.

**Response:**
```json
{
  "total": 53687091200,
  "used": 32000000000,
  "free": 21687091200,
  "route_count": 15,
  "preserved_count": 3,
  "hidden_count": 1
}
```

---

## Routes

### `GET /v1/devices/{dongleId}/routes`
Paginated route list, sorted by route counter (newest first).

**Query params:**
| Param | Default | Description |
|-------|---------|-------------|
| `limit` | 25 | Max routes to return |
| `before_counter` | 999999999 | Pagination cursor (route counter) |

**Response:** Array of route objects with `route_counter` and `is_preserved` fields.

### `GET /v1/devices/{dongleId}/routes_segments`
Route detail with segment timing data. Triggers on-demand enrichment when filtering by route.

**Query params:**
| Param | Default | Description |
|-------|---------|-------------|
| `route_str` | _(none)_ | Filter to specific route fullname |
| `limit` | 100 | Max routes |

**Response:** Array of route objects with additional segment fields:
```json
{
  "fullname": "abc123/2026-02-20--10-47-46",
  "segment_numbers": [0, 1, 2, 3],
  "segment_start_times": [1740000000000, ...],
  "segment_end_times":   [1740000060000, ...],
  "start_time_utc_millis": 1740000000000,
  "end_time_utc_millis": 1740000240000,
  "is_preserved": false
}
```

### `GET /v1/devices/{dongleId}/routes/preserved`
List all preserved (starred) routes.

**Response:** Array of route objects with `is_preserved: true`.

---

## Route Detail

### `GET /v1/route/{routeName}/`
Single route with full metadata. Triggers on-demand enrichment (GPS extraction, engagement computation, reverse geocoding).

**Response:**
```json
{
  "fullname": "abc123/2026-02-20--10-47-46",
  "dongle_id": "abc123",
  "create_time": 1740000000,
  "start_time": "2026-02-20T10:47:46",
  "end_time": "2026-02-20T10:51:46",
  "maxqlog": 3,
  "distance_m": 8370.0,
  "start_lat": 31.2304,
  "start_lng": 121.4737,
  "end_lat": 31.2350,
  "end_lng": 121.4800,
  "start_address": "Zhongshan Rd",
  "end_address": "Nanjing Rd",
  "engagement_pct": 85,
  "git_commit": "abc1234",
  "device_type": "tici",
  "is_preserved": false,
  "url": "http://192.168.1.100:8082/connectdata/abc123/2026-02-20--10-47-46",
  "bookmarks": [
    {"time": 45.2, "type": "altButton2", "segment": 0, "offset": 45.2}
  ]
}
```

`engagement_pct` is distance-based: `round(engaged_meters / total_route_meters * 100)`.

### `DELETE /v1/route/{routeName}/`
Soft-delete (hide) a route. Can be undone by removing from hidden list.

**Response:**
```json
{"success": 1}
```

### `POST /v1/route/{routeName}/enrich`
Force re-enrichment: clears cached coords.json/events.json and re-parses from rlog.

**Response:** Route object with `cleared_files` list.

### `GET /v1/route/{routeName}/files`
List available files per segment.

**Response:**
```json
{
  "cameras":  ["http://.../0/fcamera.hevc", "http://.../1/fcamera.hevc"],
  "ecameras": ["http://.../0/ecamera.hevc", ""],
  "dcameras": ["", ""],
  "logs":     ["http://.../0/rlog.zst", "http://.../1/rlog.zst"],
  "qcameras": ["http://.../0/qcamera.ts", "http://.../1/qcamera.ts"],
  "qlogs":    ["http://.../0/qlog.zst", ""]
}
```
Empty string means that file is not available for that segment.

### `GET /v1/route/{routeName}/share_signature`
Dummy share signature for local use.

**Response:**
```json
{"exp": "9999999999", "sig": "local"}
```

---

## Route Actions

### `POST /v1/route/{routeName}/note`
Set or update a route note.

**Body:**
```json
{"note": "Great highway test drive"}
```

**Response:**
```json
{"status": "ok"}
```

### `POST /v1/route/{routeName}/preserve`
Mark route as preserved (starred). Cleanup keeps preserved routes unless free space drops below the emergency line (10 GB on a small disk; 10 % of the disk plus 3 GiB on a large one).

**Response:**
```json
{"success": 1}
```

### `DELETE /v1/route/{routeName}/preserve`
Remove preservation.

**Response:**
```json
{"success": 1}
```

### `GET /v1/route/{routeName}/download`
Download route data as a streaming tar.gz archive.

**Query params:**
| Param | Default | Description |
|-------|---------|-------------|
| `files` | `rlog` | Comma-separated file types: `rlog`, `qcamera`, `fcamera`, `ecamera`, `qlog` |
| `segments` | _(all)_ | Comma-separated segment numbers: `0,1,2` |

**Response:** `application/gzip` — tar.gz archive of requested files.

**Example:** `GET /v1/route/abc123|2026-02-20--10-47-46/download?files=rlog,qcamera&segments=0,1`

---

## Frame Extraction

Both endpoints extract a full-resolution frame (1928x1208) from fcamera.hevc and embed rich EXIF metadata.

### `GET /v1/route/{routeName}/frame?t=123.45`
URL-friendly frame extraction. Open in browser or use in `<img>` tags.

**Query params:**
| Param | Default | Description |
|-------|---------|-------------|
| `t` | `0` | Time in seconds from route start |

**Response:** `image/jpeg` with EXIF metadata. Cached for 24h (`Cache-Control: public, max-age=86400`).

**Example:** `GET /v1/route/abc123|2026-02-20--10-47-46/frame?t=75.30`

### `POST /v1/route/{routeName}/screenshot`
Screenshot with download disposition (triggers browser download).

**Body:**
```json
{"time": 123.45}
```

**Response:** `image/jpeg` with `Content-Disposition: attachment; filename="2026-02-20--10-47-46_02m03s.jpg"`.

### EXIF Metadata

Both frame endpoints embed the following EXIF data:

| Field | Source | Description |
|-------|--------|-------------|
| GPS Latitude/Longitude | coords.json | WGS84 decimal degrees |
| GPS Direction | Computed | True-north bearing from consecutive GPS points |
| GPS Speed | coords.json | km/h |
| DateTimeOriginal | create_time + t | UTC timestamp |
| ImageDescription | Route ref | `{dongle_id}/{route_date}/{local_id}/{segment}/{offset}` |
| UserComment | JSON | Structured metadata (see below) |

**UserComment JSON structure:**
```json
{
  "route": "abc123/2026-02-20--10-47-46/00000042--abcdef1234/2/15.30",
  "camera": {
    "model": "AR0231",
    "width": 1928,
    "height": 1208,
    "focal_length_px": 2648.0,
    "hfov_deg": 40.0,
    "vfov_deg": 25.7
  },
  "pose": {
    "height_m": 1.22,
    "pitch_deg": -1.234,
    "yaw_deg": 0.567,
    "roll_deg": 0.012
  },
  "speed_ms": 16.67,
  "bearing_deg": 135.0
}
```

**Notes:**
- First request for a segment is slower (~1.5s) due to one-time HEVC→MP4 muxing
- Subsequent requests for the same segment seek directly in the cached MP4
- Camera intrinsics are from the tici AR0231 sensor (fixed)
- Camera pose comes from extrinsicsCalibration in the qlog/rlog (cached per segment)

---

## HUD Video Rendering

Pre-render the openpilot HUD overlay to an MP4 video with the headless renderer (`render_clip_headless.py`).

### `POST /v1/route/{routeName}/hud/prerender`
Start a HUD video render job.

**Body:**
```json
{
  "start": 0,
  "end": 240
}
```

| Param | Default | Description |
|-------|---------|-------------|
| `start` | `0` | Start time in seconds (rounded to a whole second) |
| `end` | full route | End time in seconds (rounded to a whole second) |

The renderer has one output format (the full-size layout at 20 fps); other body fields are ignored.

**Response:**
```json
{
  "status": "rendering",
  "elapsed_sec": 0,
  "total_sec": 240,
  "estimated_mb": 90,
  "wall_duration": 1215
}
```
`status` is `complete` straight away when that range is already rendered. `estimated_mb` and `wall_duration` are rough estimates.

Errors (`{"error": "..."}`): `400` invalid range; `409` a HUD video for another route is still rendering (one render runs at a time), or the vehicle is driving; `503` rendering is not available on this device.

### `GET /v1/route/{routeName}/hud/progress`
Poll render progress.

**Response:**
```json
{
  "status": "rendering",
  "elapsed_sec": 120,
  "total_sec": 240
}
```
Status values: `idle` (no render for this route, for example after a server restart), `rendering`, `complete`, `error` (with an `error` string; this includes a render process that exited without finishing and a render stopped because the vehicle went onroad).

### `POST /v1/route/{routeName}/hud/cancel`
Stop a running render and discard its partial output. A finished render is never deleted.

**Response:** `{"status": "cancelled"}`, or `{"status": "idle"}` when nothing was running.

### `GET /v1/route/{routeName}/hud/video?start=<sec>&end=<sec>`
Download the finished HUD MP4 for exactly that range (the same `start`/`end` sent to `prerender`).

**Response:** `video/mp4` file. `400` if `start`/`end` are missing; `404` (`{"error": "..."}`) if that range has no finished render; `409` while the vehicle is driving.

---

## Dashcam Clips

Export a window of camera footage as a hardware-transcoded H.264 MP4. Clips are encoded one at a time in the background while the device is offroad, and stored outside the route data, so route cleanup never deletes them. Requesting a clip preserves its route.

### `POST /v1/route/{routeName}/clips`
Queue one clip per requested camera.

**Body:**
```json
{
  "start_sec": 5,
  "end_sec": 25,
  "cameras": ["road", "driver"],
  "bitrate_mbps": 8,
  "name": "evidence"
}
```

| Param | Default | Description |
|-------|---------|-------------|
| `start_sec` | _(required)_ | Window start, seconds from route start |
| `end_sec` | _(required)_ | Window end; the window must be 1-120 s long |
| `cameras` | _(required)_ | Any of `road`, `wide`, `driver` |
| `bitrate_mbps` | `8` | One of `5`, `8`, `12` |
| `name` | route date + camera + window | Base filename (no path separators, no leading `.`); `.mp4` is appended and a numeric suffix added on collision |

The window is clamped to the footage that exists; `clamped` reports whether that happened.

**Response (202):**
```json
{
  "clips": [
    {
      "filename": "evidence.mp4",
      "status": "queued",
      "requested_at": 1761550000.0,
      "route": "dongle/2026-10-27--08-00-00",
      "local_id": "00000100--def456",
      "camera": "road",
      "start_sec": 5.0,
      "end_sec": 25.0,
      "clamped": false,
      "bitrate_mbps": 8,
      "duration_sec": 20.0,
      "encode_start_sec": 5.0,
      "estimate_bytes": 20000000,
      "size": null,
      "error": null,
      "provenance": {"wall_start_epoch": null, "gps": null},
      "eta_sec": 2.47
    }
  ],
  "clamped": false
}
```

Errors (`{"error": "..."}`): `400` invalid window, cameras, bitrate or name; `409` requested footage is missing or there is not enough free space; `503` no clip encoder is available on the device.

### `GET /v1/route/{routeName}/clips`
Clips of this route (newest first) and the footage available per camera.

**Response:**
```json
{
  "clips": [],
  "cameras": {"road": [[0, 60]]},
  "supported": true,
  "free_bytes": 53687091200
}
```
`cameras` maps each camera to `[start_sec, end_sec]` ranges that have footage.

### `GET /v1/clips`
All clips, newest first.

**Response:**
```json
{
  "clips": [],
  "total_bytes": 0,
  "supported": true,
  "free_bytes": 53687091200
}
```
`total_bytes` counts `ready` clips only. `eta_sec` is an estimated encode time.

### `GET /v1/clips/{filename}`
Download a finished clip.

**Response:** `video/mp4` with `Content-Disposition: attachment`; HTTP Range requests are supported. Returns 404 unless the clip is `ready`, 400 for an invalid filename.

### `DELETE /v1/clips/{filename}`
Delete a clip (any status).

**Response:**
```json
{"status": "ok", "filename": "evidence.mp4"}
```

Status values: `queued`, `encoding`, `ready`, `error` (see `error` for the reason).

**Onroad rules:** while the vehicle is driving, creating clips (`POST`), deleting (`DELETE`) and downloading (`GET /v1/clips/{filename}`) return 409 with `isOnroad: true`. Both listings stay available. The encoder worker pauses while driving and resumes offroad.

---

## Media Files

### `GET /connectdata/{dongleId}/{routeDate}/{segment}/{filename}`
Serve raw media files from route data.

**Allowed files:** `fcamera.hevc`, `ecamera.hevc`, `dcamera.hevc`, `qcamera.ts`, `rlog.zst`, `rlog`, `qlog.zst`, `qlog`, `sprite.jpg`

**Derived files** (generated on demand from rlog, cached to disk):
- `coords.json` — GPS coordinates with timestamps
- `events.json` — Driving events (engagements, disengagements, alerts)

**Special path — HUD frame:**
`GET /connectdata/{dongleId}/{routeDate}/{segment}/hud?t=15000`
Returns a rendered HUD overlay frame at time `t` (milliseconds within segment). Response: `image/webp`.

**Content types:**
| Extension | Type |
|-----------|------|
| `.ts` | `video/mp2t` |
| `.hevc` | `video/hevc` |
| `.zst` | `application/zstd` |
| `.jpg` | `image/jpeg` |

---

## Health

### `GET /health`
Server health check.

**Response:**
```json
{"status": "ok"}
```

---

## Notes

- **CORS**: All responses include `Access-Control-Allow-Origin: *`
- **Route name encoding**: Use `|` instead of `/` in URL path segments (e.g., `abc123|2026-02-20--10-47-46`)
- **SPA fallback**: Any unmatched GET request serves the frontend `index.html`
- **Enrichment**: Routes are enriched on-demand (GPS, geocoding, engagement) when first viewed
- **Thread pool**: rlog parsing uses a single-worker executor to bound memory (one rlog decompression at a time)
