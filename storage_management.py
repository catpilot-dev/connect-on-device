"""
Storage management for Connect on Device.

Reclaims disk on the data partition and caps COD's own caches; also builds
route downloads, streamed as tar.gz in bounded chunks.

run_cleanup() is COD's own reclaim pass. openpilot's deleter runs separately
and deletes the oldest segments, saved or not, below max(5 GiB, 10 % of the
disk); COD's lines (cleanup_thresholds()) sit a margin above that, so COD
reclaims first and its rules decide what goes:
- Recycled routes: auto-purge after 7 days
- COD-saved routes: respected unless emergency (below the emergency line:
  10 GiB on a small disk, the deleter's trigger + 3 GiB on a large one)
- user.preserve routes: openpilot's rule (see preserved_routes()). loggerd
  sets the xattr on the segment being written when a userBookmark arrives
  (catpilot's screen_capture plugin sends one per screen tap); COD sets it on
  a clip's source segments (handlers/clips.py). Only the newest
  PRESERVE_COUNT such segments protect their routes; older tapped routes are
  ordinary candidates.
- Target: the phase 1 line free (20 GiB on a small disk, the deleter's
  trigger + 10 GiB on a large one)
- Route reclaim runs while driving too (the route being recorded is never
  touched); the cache sweeps wait for an offroad pass.
Hiding and preserving routes themselves live in route_store.py.
"""

import logging
import os
import shutil
import tarfile
import time
from pathlib import Path

from route_store import _route_counter

logger = logging.getLogger("connect.storage")

# File types available for download
DOWNLOAD_FILES = {
    "rlog": ["rlog.zst", "rlog"],
    "qcamera": ["qcamera.ts"],
    "fcamera": ["fcamera.hevc"],
    "ecamera": ["ecamera.hevc"],
    "qlog": ["qlog.zst", "qlog"],
}

# COD cleanup thresholds: the minimums. The lines run_cleanup() uses scale
# with the disk; see thresholds_for_total().
MIN_FREE_BYTES = 20 * 1024 * 1024 * 1024   # 20 GiB — phase 1 line, at least
EMERGENCY_BYTES = 10 * 1024 * 1024 * 1024   # 10 GiB — phase 2 (emergency) line, at least

# openpilot's deleter (system/loggerd/deleter.py MIN_BYTES / MIN_PERCENT)
# deletes the oldest segments, saved or not, while free space is under
# DELETER_MIN_BYTES or under DELETER_MIN_PERCENT of the filesystem. Mirrored
# here, not imported: the deleter module pulls in openpilot's runtime.
DELETER_MIN_BYTES = 5 * 1024 * 1024 * 1024
DELETER_MIN_PERCENT = 10

# How far above the deleter's trigger COD's lines sit, so COD reclaims first
# and its rules decide what goes. Cleanup runs every 5 minutes and a comma
# three records about 0.22 GiB per minute (775.76 GiB over 3565 one-minute
# segments), so one cycle can consume about 1.1 GiB. The emergency margin
# exceeds that, so free space cannot cross the deleter's line between two COD
# passes; the phase 1 margin leaves room for several cycles.
PHASE1_MARGIN = 10 * 1024 * 1024 * 1024
EMERGENCY_MARGIN = 3 * 1024 * 1024 * 1024
RECYCLE_TTL = 7 * 86400                      # 7 days before recycled routes auto-purge
ACTIVE_WRITE_WINDOW = 300                    # 5 min — a route touched this recently may be recording

# openpilot's deleter (system/loggerd/deleter.py): the newest PRESERVE_COUNT
# segments whose user.preserve xattr equals PRESERVE_ATTR_VALUE are kept,
# each with its two prior segments.
PRESERVE_ATTR_NAME = b"user.preserve"
PRESERVE_ATTR_VALUE = b"1"
PRESERVE_COUNT = 5


def get_storage_info(store) -> dict:
    """Get disk usage stats for the data directory."""
    stat = shutil.disk_usage(store.data_dir)
    return {
        "total": stat.total,
        "used": stat.used,
        "free": stat.free,
        "percent_free": round(stat.free / stat.total * 100, 1),
        "hidden_count": len(store._hidden),
        "preserved_count": len(store._preserved),
    }


def _read_preserve_xattr(seg_dir) -> bytes | None:
    """The segment dir's user.preserve value, or None if unset or unreadable."""
    try:
        return os.getxattr(str(seg_dir), PRESERVE_ATTR_NAME)
    except OSError:
        return None


def preserved_routes(store) -> set[str]:
    """Routes openpilot's deleter would keep for their user.preserve xattr.

    Walks every segment newest first (route counter, then segment number)
    and takes the first PRESERVE_COUNT whose xattr equals b"1". The deleter
    also keeps the two segments before each; they belong to the same route,
    so protecting the whole route covers them.
    """
    segments = [(_route_counter(lid), seg["number"], lid, seg["path"])
                for lid, info in store._raw.items() for seg in info["segments"]]
    segments.sort(key=lambda s: (s[0], s[1]), reverse=True)
    protected = set()
    found = 0
    for _, _, lid, path in segments:
        if found == PRESERVE_COUNT:
            break
        if _read_preserve_xattr(path) == PRESERVE_ATTR_VALUE:
            protected.add(lid)
            found += 1
    return protected


def _free_bytes(store) -> int:
    """Current free bytes on the data partition."""
    return shutil.disk_usage(store.data_dir).free


def thresholds_for_total(total_bytes: int) -> tuple[int, int]:
    """(phase 1 line, emergency line) in free bytes for a disk of this size.

    The deleter acts below max(DELETER_MIN_BYTES, DELETER_MIN_PERCENT % of
    total); each line sits its margin above that, and never below the
    MIN_FREE_BYTES / EMERGENCY_BYTES minimums, so small disks keep 20 / 10 GiB.
    """
    pct_floor = -(-total_bytes * DELETER_MIN_PERCENT // 100)   # ceil: deleter compares exactly
    deleter_floor = max(DELETER_MIN_BYTES, pct_floor)
    return (max(MIN_FREE_BYTES, deleter_floor + PHASE1_MARGIN),
            max(EMERGENCY_BYTES, deleter_floor + EMERGENCY_MARGIN))


def cleanup_thresholds(store) -> tuple[int, int]:
    """(phase 1 line, emergency line) for the store's data disk.

    shutil.disk_usage's total and free are f_blocks and f_bavail times
    f_frsize: the quantities the deleter's percent and bytes checks use.
    """
    return thresholds_for_total(shutil.disk_usage(store.data_dir).total)


def run_cleanup(store) -> dict:
    """Single cleanup pass. Blocking (disk walks, rmtree): run it off the event loop.

    Phase 0:  Expired recycled routes (>7 days) — always, regardless of storage.
    Phase 0b: Aged-out invalid stubs (>7 days) — always, regardless of storage.
    Phase 1a: Remaining recycle-bin routes (deleted + invalid) — when free is
              under the phase 1 line, reclaimed BEFORE any still-valid route
              since they're already discarded.
    Phase 1:  Normal routes (not saved, not protected) — when free is under
              the phase 1 line.
    Phase 2:  COD-saved routes — emergency only, when free is under the
              emergency line after phase 1.

    The lines come from cleanup_thresholds(), recomputed from the disk's
    size every pass: max(20 GiB, deleter trigger + 10 GiB) and
    max(10 GiB, deleter trigger + 3 GiB), where the trigger is openpilot's
    max(5 GiB, 10 % of the disk). On a large disk 10 % dwarfs the fixed
    minimums; without the margin the deleter would act first and take saved
    routes oldest first.

    Protected routes (preserved_routes(): those holding the newest five
    user.preserve segments, openpilot's rule) are skipped by phases 0b, 1a,
    1 and 2. Any other route carrying the xattr is an ordinary candidate.
    Phase 0 ignores the xattr: the user deleted those routes explicitly and
    the 7-day grace has run out. The protected set is computed at most once
    per pass, and only when a phase is about to delete something.

    Route reclaim runs whatever the driving state, since a long drive can
    fill the disk and openpilot's deleter knows nothing about COD-saved
    routes; _delete_route_from_disk() refuses the route being recorded. The
    cache sweeps at the end are skipped onroad: the onroad guard refuses the
    endpoints that fill those caches, so they cannot grow while driving, and
    the next offroad pass sweeps them.

    Returns summary of actions taken.
    """
    now = time.time()
    deleted = []
    protected_cache = []

    def protected() -> set[str]:
        if not protected_cache:
            protected_cache.append(preserved_routes(store))
        return protected_cache[0]

    # ── Phase 0: Expired recycled routes (always, xattr ignored) ────────
    expired = [
        (lid, hide_time) for lid, hide_time in list(store._hidden.items())
        if now - hide_time > RECYCLE_TTL and lid in store._raw
    ]
    for lid, hide_time in expired:
        age_days = (now - hide_time) / 86400
        if not _delete_route_from_disk(store, lid):
            continue
        deleted.append({"route": lid, "reason": "recycled_expired", "age_days": round(age_days, 1)})
        logger.info("Cleanup: purged expired recycled route %s (%.1f days old)", lid, age_days)

    # ── Phase 0b: Aged-out invalid stubs (always) ───────────────────────
    # Single-segment boot/aborted stubs (maxqlog 0, no distance) never enter
    # _hidden, so Phase 0 never sees them and they linger in the recycled bin
    # until storage runs low. Purge those older than the recycle TTL, aged by
    # segment mtime (unenriched stubs have no reliable create_time).
    for lid, info in list(store._raw.items()):
        if lid in store._hidden or lid in store._preserved:
            continue
        segs = info["segments"]
        if max((s["number"] for s in segs), default=0) >= 1:
            continue  # multi-segment — not a stub
        if store._calc_route_distance(lid, segs):
            continue  # has distance — a real (short) drive, keep
        try:
            mtime = max(Path(s["path"]).stat().st_mtime for s in segs)
        except (OSError, ValueError):
            continue
        age_days = (now - mtime) / 86400
        if now - mtime <= RECYCLE_TTL:
            continue  # keep recent stubs briefly (may be mid-recording)
        if lid in protected():
            continue
        if not _delete_route_from_disk(store, lid):
            continue
        deleted.append({"route": lid, "reason": "stub_expired", "age_days": round(age_days, 1)})
        logger.info("Cleanup: purged aged stub route %s (%.1f days old)", lid, age_days)

    # Lines for this disk, above openpilot's deleter trigger (see
    # thresholds_for_total()); 20 GiB / 10 GiB on a small disk.
    phase1_line, emergency_line = cleanup_thresholds(store)

    # ── Phase 1a: Reclaim the recycle bin first when free < phase 1 line ─
    # Routes already in the recycle bin (user-deleted + invalid) should be
    # reclaimed before any still-valid route, even inside their 7-day grace.
    # Order: deleted routes first (oldest-deleted first), then invalid stubs;
    # COD-saved and protected routes are skipped.
    free = _free_bytes(store)
    if free < phase1_line:
        def _recycle_key(r):
            deleted_first = 0 if r.get("recycled_reason") == "deleted" else 1
            age = r.get("hidden_at") or _route_counter(r.get("_local_id", ""))
            return (deleted_first, age)

        for r in sorted(store.get_recycled_routes(), key=_recycle_key):
            lid = r["_local_id"]
            if lid in store._preserved or lid in protected():
                continue
            if not _delete_route_from_disk(store, lid):
                continue
            deleted.append({"route": lid, "reason": "recycled_low_storage",
                            "recycled_reason": r.get("recycled_reason")})
            logger.info("Cleanup: purged recycled route %s (%s, low storage)",
                        lid, r.get("recycled_reason"))
            free = _free_bytes(store)
            if free >= phase1_line:
                break

    # ── Phase 1: Normal routes when free < phase 1 line ─────────────────
    free = _free_bytes(store)
    if free < phase1_line:
        # Candidates: not saved, not hidden, not protected
        candidates = []
        for lid in list(store._raw.keys()):
            if lid in store._preserved or lid in store._hidden:
                continue
            if lid in protected():
                continue
            candidates.append(lid)

        def _has_bookmarks(lid: str) -> bool:
            meta = store._metadata.get(lid) or {}
            return bool(meta.get("bookmarks")
                        or (meta.get("hud_capture_state") or {}).get("bookmarks"))

        # Oldest first by route counter; bookmarked routes go last so their
        # footage survives until the screenshot worker has extracted the taps.
        candidates.sort(key=lambda lid: (_has_bookmarks(lid), _route_counter(lid)))

        for lid in candidates:
            if not _delete_route_from_disk(store, lid):
                continue
            deleted.append({"route": lid, "reason": "low_storage"})
            logger.info("Cleanup: deleted normal route %s (low storage)", lid)
            free = _free_bytes(store)
            if free >= phase1_line:
                break

    # ── Phase 2: Emergency — COD-saved routes when free < emergency line ─
    free = _free_bytes(store)
    if free < emergency_line:
        saved = [lid for lid in list(store._preserved) if lid in store._raw]
        saved.sort(key=_route_counter)
        for lid in saved:
            if lid in protected():
                continue
            if not _delete_route_from_disk(store, lid):
                continue
            deleted.append({"route": lid, "reason": "emergency"})
            logger.warning("Cleanup: deleted SAVED route %s (emergency, free %d < %d bytes)",
                           lid, free, emergency_line)
            free = _free_bytes(store)
            if free >= emergency_line:
                break

    # Cache sweeps are offroad work: nothing fills these caches while driving.
    if not store._is_onroad():
        _sweep_caches()

    if deleted:
        store._rebuild_routes()
        store._save_metadata()

    return {"free_bytes": free, "deleted": deleted}


def _sweep_caches():
    """Cap COD's own caches. run_cleanup() calls this only offroad."""
    # ── Screenshots: cap at 500MB, delete oldest when exceeded ──────────
    from handlers.screenshots import SCREENSHOTS_DIR
    _cleanup_screenshots(SCREENSHOTS_DIR)

    # ── HLS cache eviction: keep only the most recent route ─────────────
    from config import COD_CACHE_DIR, COD_HUD_CACHE_DIR
    hls_cache = Path(COD_CACHE_DIR) / "qcamera_hls"
    if hls_cache.exists():
        cached = sorted(hls_cache.iterdir(), key=lambda d: d.stat().st_mtime, reverse=True)
        for d in cached[1:]:  # evict all but newest
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)

    # ── HUD render cache: cap at 500MB, delete oldest MP4s ────────────
    _cleanup_hud_cache(COD_HUD_CACHE_DIR)

    # ── General cache: cap MP4 muxes at 500MB, delete oldest ──────────
    _cleanup_media_cache(COD_CACHE_DIR)

    # ── Per-segment JSON caches (hud_data overlay frames, frame times) ─
    _cleanup_json_cache(os.path.join(COD_CACHE_DIR, "hud_data"), JSON_CACHE_MAX_BYTES)
    _cleanup_json_cache(os.path.join(COD_CACHE_DIR, "frame_times"), JSON_CACHE_MAX_BYTES)


SCREENSHOT_MAX_BYTES = 500 * 1024 * 1024  # 500 MB cap for screenshots
HUD_CACHE_MAX_BYTES = 500 * 1024 * 1024   # 500 MB cap for HUD renders
MEDIA_CACHE_MAX_BYTES = 500 * 1024 * 1024 # 500 MB cap for MP4 muxes in general cache
JSON_CACHE_MAX_BYTES = 200 * 1024 * 1024  # 200 MB cap for per-segment JSON caches


# A running render rewrites its partial MP4, status file and preview.jpg
# continuously; anything untouched this long belongs to no running or
# just-finished render.
HUD_STALE_SEC = 6 * 3600


def _hud_render_tag() -> str:
    from handlers.hud import RENDER_TAG
    return RENDER_TAG


def _cleanup_hud_cache(hud_cache_dir: str):
    """Sweep the HUD render cache.

    - In-progress renders (*.partial.mp4), preview.jpg(.tmp), and the
      per-render {local_id}_{start}_{end}.status.json / .log files are removed
      once untouched for HUD_STALE_SEC. Side files are keyed by local_id and
      MP4s by fullname, so they cannot be matched by name.
    - Finished MP4s rendered under another tag than handlers.hud.RENDER_TAG
      are never served again and are removed.
    - Current finished MP4s are evicted oldest first while over the size cap.
    """
    if not os.path.isdir(hud_cache_dir):
        return
    current_suffix = f"_{_hud_render_tag()}.mp4"
    now = time.time()
    mp4s = []
    total = 0
    for name in os.listdir(hud_cache_dir):
        path = os.path.join(hud_cache_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if name.endswith(".partial.mp4") or name.endswith((".status.json", ".status.json.tmp", ".log")) \
                or name in ("preview.jpg", "preview.jpg.tmp"):
            if now - st.st_mtime > HUD_STALE_SEC:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        elif name.endswith(".mp4"):
            if not name.endswith(current_suffix):
                try:
                    os.unlink(path)
                    logger.info("HUD cache cleanup: deleted superseded render %s", name)
                except OSError:
                    pass
                continue
            mp4s.append((st.st_mtime, path, st.st_size))
            total += st.st_size

    if total <= HUD_CACHE_MAX_BYTES:
        return

    # Delete oldest MP4s until under cap
    mp4s.sort()  # oldest first
    for mtime, path, size in mp4s:
        if total <= HUD_CACHE_MAX_BYTES:
            break
        try:
            os.unlink(path)
            total -= size
            logger.info("HUD cache cleanup: deleted %s (%.1fMB)", os.path.basename(path), size / 1024 / 1024)
        except OSError:
            pass


def _cleanup_screenshots(screenshots_dir: str):
    """Delete oldest screenshots when total size exceeds cap."""
    if not os.path.isdir(screenshots_dir):
        return
    files = []
    total = 0
    for name in os.listdir(screenshots_dir):
        if not name.lower().endswith('.png'):
            continue
        path = os.path.join(screenshots_dir, name)
        try:
            stat = os.stat(path)
            files.append((path, stat.st_mtime, stat.st_size))
            total += stat.st_size
        except OSError:
            continue

    if total <= SCREENSHOT_MAX_BYTES:
        return

    # Sort oldest first
    files.sort(key=lambda f: f[1])
    for path, _, size in files:
        if total <= SCREENSHOT_MAX_BYTES:
            break
        try:
            os.remove(path)
            total -= size
            logger.info("Cleanup: deleted screenshot %s", os.path.basename(path))
        except OSError:
            pass


def _cleanup_json_cache(cache_dir: str, max_bytes: int):
    """Delete oldest .json entries in a per-segment cache dir over the cap."""
    if not os.path.isdir(cache_dir):
        return
    entries = []
    total = 0
    for name in os.listdir(cache_dir):
        if not name.endswith('.json'):
            continue
        path = os.path.join(cache_dir, name)
        try:
            stat = os.stat(path)
            entries.append((stat.st_mtime, path, stat.st_size))
            total += stat.st_size
        except OSError:
            continue
    if total <= max_bytes:
        return
    entries.sort()  # oldest first
    for _, path, size in entries:
        if total <= max_bytes:
            break
        try:
            os.unlink(path)
            total -= size
        except OSError:
            pass


def _cleanup_media_cache(cache_dir: str):
    """Delete oldest MP4 muxes in the general cache when total size exceeds cap.
    Only targets .mp4 files directly in cache_dir (not subdirectories like qcamera_hls/)."""
    if not os.path.isdir(cache_dir):
        return
    mp4s = []
    total = 0
    for name in os.listdir(cache_dir):
        if not name.endswith('.mp4'):
            continue
        path = os.path.join(cache_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            stat = os.stat(path)
            mp4s.append((stat.st_mtime, path, stat.st_size))
            total += stat.st_size
        except OSError:
            continue

    if total <= MEDIA_CACHE_MAX_BYTES:
        return

    mp4s.sort()  # oldest first
    for mtime, path, size in mp4s:
        if total <= MEDIA_CACHE_MAX_BYTES:
            break
        try:
            os.unlink(path)
            total -= size
            logger.info("Media cache cleanup: deleted %s (%.1fMB)", os.path.basename(path), size / 1024 / 1024)
        except OSError:
            pass


# Files loggerd owns. Segment *directory* mtime is not usable: COD writes its
# own events.json/coords.json caches into the same directories, so viewing an
# old route would otherwise make it look like a live recording.
_LOGGERD_FILES = ("rlog", "rlog.zst", "qlog", "qlog.zst",
                  "fcamera.hevc", "ecamera.hevc", "dcamera.hevc", "qcamera.ts")


def is_being_written(store, local_id: str) -> bool:
    """True if loggerd still appears to be recording into this route.

    The drive in progress looks exactly like an "invalid" stub for its first
    minute — maxqlog 0 and no distance yet — so it lands in the recycle bin
    that low-storage reclaim empties, and nothing else in this module knows
    about driving state. Requires both: the vehicle is onroad (loggerd only
    records then) and a loggerd-owned file was written within the window.
    """
    info = store._raw.get(local_id)
    if not info or not store._is_onroad():
        return False
    now = time.time()
    for seg in info["segments"]:
        seg_path = Path(seg["path"])
        for name in _LOGGERD_FILES:
            try:
                if now - (seg_path / name).stat().st_mtime <= ACTIVE_WRITE_WINDOW:
                    return True
            except OSError:
                continue
    return False


def _delete_route_from_disk(store, local_id: str):
    """Remove all segment directories for a route from disk and clean up state.

    Returns False, keeping the route's state, if any directory survives.
    The caller rebuilds the store's indexes once after its pass.

    Refuses to touch a route that is still being written — COD must never
    destroy the drive in progress. Enforced here rather than per phase so no
    reclaim path can forget it (same reasoning as the onroad middleware).
    """
    if is_being_written(store, local_id):
        logger.warning("Cleanup: refused to delete %s — still being recorded", local_id)
        return False

    info = store._raw.get(local_id)
    if info:
        for seg in info["segments"]:
            seg_path = Path(seg["path"])
            if seg_path.exists():
                shutil.rmtree(seg_path, ignore_errors=True)
        left = [seg["path"] for seg in info["segments"] if Path(seg["path"]).exists()]
        if left:
            logger.warning("Cleanup: could not remove %s (%d segment dirs remain)", local_id, len(left))
            return False

    store._hidden.pop(local_id, None)
    store._preserved.discard(local_id)
    # Replaced, not popped: request handlers iterate _raw while this runs in a worker.
    store._raw = {lid: v for lid, v in store._raw.items() if lid != local_id}
    store._metadata.pop(local_id, None)
    return True


DOWNLOAD_CHUNK = 256 * 1024  # largest buffer a download holds or hands on


def download_file_list(store, local_id: str, file_types: list[str],
                       segments: list[int] | None = None) -> list[tuple[Path, str]]:
    """(path, arcname) for each requested file present on disk, segment order.

    Args:
        store: RouteStore instance
        local_id: Route local_id (e.g. "00000042--abc123")
        file_types: List of file type keys from DOWNLOAD_FILES
        segments: Optional list of segment numbers to include (None = all)
    """
    info = store._raw.get(local_id)
    if not info:
        return []

    files = []
    for seg in sorted(info["segments"], key=lambda s: s["number"]):
        if segments is not None and seg["number"] not in segments:
            continue
        seg_path = Path(seg["path"])
        seg_name = f"{local_id}--{seg['number']}"
        for ftype in file_types:
            for fname in DOWNLOAD_FILES.get(ftype, []):
                fpath = seg_path / fname
                if fpath.exists():
                    files.append((fpath, f"{seg_name}/{fname}"))
                    break  # use first match (e.g. rlog.zst over rlog)
    return files


class _ChunkWriter:
    """File-like sink that hands send() pieces of at most DOWNLOAD_CHUNK bytes."""

    def __init__(self, send):
        self._send = send
        self._buf = bytearray()
        self._failed = None

    def _hand_on(self, chunk: bytes):
        # tarfile flushes again while unwinding from a failed send
        if self._failed:
            raise self._failed
        try:
            self._send(chunk)
        except BaseException as e:
            self._failed = e
            raise

    def write(self, data) -> int:
        self._buf += data
        while len(self._buf) >= DOWNLOAD_CHUNK:
            self._hand_on(bytes(self._buf[:DOWNLOAD_CHUNK]))
            del self._buf[:DOWNLOAD_CHUNK]
        return len(data)

    def flush_all(self):
        if self._buf:
            self._hand_on(bytes(self._buf))
            self._buf.clear()


def write_download_tar(files: list[tuple[Path, str]], send) -> None:
    """Stream a tar.gz of files to send(chunk), which may block (backpressure).

    Runs in a worker thread. Stream mode never seeks, so nothing is held
    beyond one chunk; the payload (HEVC, zstd logs) is already compressed,
    hence the fastest gzip level. An exception from send() aborts the archive.
    """
    sink = _ChunkWriter(send)
    with tarfile.open(fileobj=sink, mode="w|gz", compresslevel=1) as tar:
        for fpath, arcname in files:
            tar.add(str(fpath), arcname=arcname)
    sink.flush_all()
