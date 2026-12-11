"""OSM offline tiles, as read by speedlimitd: manifest, download, swap, scan, delete.

COD refreshes the `offline_hw` tile set from catpilot's own monthly build.
CI publishes one archive per 2x2 degree cell plus a manifest.json (see the
plugins repo, docs/superpowers/specs/2026-12-11-osm-hw-tiles-publish-design.md).
Tiles are stored under /data/media/0/osm/offline_hw/<lat>/<lon>/ and each
cell is replaced atomically, so speedlimitd never reads a half-written cell.

Grid: 2 degree x 2 degree cells, lat/lon aligned to even integers.
Archive entries: offline_hw/<lat>/<lon>/<tile>, relative paths only.

The legacy offline/ folder (pfeifer tiles) is neither read nor touched here.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import socket
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger("connect.tiles")

from config import OSM_DIR
OSM_BASE = Path(OSM_DIR)
OSM_HW = OSM_BASE / "offline_hw"
OSM_TMP = OSM_BASE / "tmp"

MANIFEST_URL = "https://github.com/catpilot-dev/plugins/releases/download/osm-hw-latest/manifest.json"
MANIFEST_TTL = 600          # seconds a fetched manifest is reused
MANIFEST_TIMEOUT = 15
MANIFEST_MAX_BYTES = 8 * 1024 * 1024
# Per socket operation, so a stalled connection fails instead of hanging.
DOWNLOAD_TIMEOUT = 30
DOWNLOAD_RETRIES = 2        # retries after the first attempt, connection/DNS errors only
RETRY_DELAY = 2.0
CHUNK_SIZE = 64 * 1024

_ASIDE_RE = re.compile(r"^\.(-?\d+)\.old$")


class DownloadCancelled(Exception):
    pass


# Module-level download state (polled by API)
_state = {
    "active": False,
    "total": 0,
    "done": 0,
    "current": None,
    "error": None,
    "cancelled": False,
}
_state_lock = threading.Lock()

# Serialises the swap and the installed.json read-modify-write (download thread
# vs. delete requests).
_swap_lock = threading.RLock()

_manifest_cache = None      # (monotonic time fetched, manifest dict)
_manifest_lock = threading.Lock()


def _snap_to_grid(lat: int, lon: int) -> tuple[int, int]:
    """Snap lat/lon to the 2-degree even grid."""
    return (lat // 2) * 2, (lon // 2) * 2


def _cell_key(lat: int, lon: int) -> str:
    return f"{lat}_{lon}"


# ─── Manifest ───────────────────────────────────────────────────────

def _is_retryable(e: BaseException) -> bool:
    """Connection and DNS failures. An HTTP status is an answer, not a blip."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    return isinstance(e, (urllib.error.URLError, ConnectionError, socket.timeout,
                          TimeoutError, socket.gaierror))


def _valid_manifest(m) -> bool:
    if not isinstance(m, dict) or m.get("schema") != 1:
        return False
    base = m.get("base_url")
    if not isinstance(m.get("build"), str) or not isinstance(base, str) \
            or not base.startswith(("https://", "http://")):
        return False
    cells = m.get("cells")
    if not isinstance(cells, list):
        return False
    for c in cells:
        if not isinstance(c, dict) or not isinstance(c.get("lat"), int) \
                or not isinstance(c.get("lon"), int) \
                or not isinstance(c.get("file"), str) or "/" in c["file"] \
                or not isinstance(c.get("sha256"), str):
            return False
    return True


def _fetch_manifest_once() -> dict:
    with urllib.request.urlopen(MANIFEST_URL, timeout=MANIFEST_TIMEOUT) as resp:
        raw = resp.read(MANIFEST_MAX_BYTES + 1)
    if len(raw) > MANIFEST_MAX_BYTES:
        raise ValueError("manifest too large")
    m = json.loads(raw)
    if not _valid_manifest(m):
        raise ValueError("unsupported or malformed manifest")
    return m


def fetch_manifest(force: bool = False, retries: int = 0) -> dict | None:
    """The published manifest, cached for MANIFEST_TTL seconds.

    Returns None when it cannot be fetched or is not a schema-1 manifest, so
    callers can still list what is on disk while offline.
    """
    global _manifest_cache
    with _manifest_lock:
        if not force and _manifest_cache is not None \
                and time.monotonic() - _manifest_cache[0] < MANIFEST_TTL:
            return _manifest_cache[1]
        attempt = 0
        while True:
            try:
                m = _fetch_manifest_once()
                _manifest_cache = (time.monotonic(), m)
                return m
            except Exception as e:
                if attempt < retries and _is_retryable(e):
                    attempt += 1
                    time.sleep(RETRY_DELAY)
                    continue
                logger.warning("Tile manifest unavailable: %s", e)
                return None


def _manifest_entry(manifest: dict, lat: int, lon: int) -> dict | None:
    for c in manifest["cells"]:
        if c["lat"] == lat and c["lon"] == lon:
            return c
    return None


# ─── installed.json ─────────────────────────────────────────────────

def _installed_path() -> Path:
    return OSM_HW / "installed.json"


def _load_installed() -> dict:
    """{"30_120": {"build": ..., "sha256": ...}}; empty when absent or unreadable."""
    try:
        data = json.loads(_installed_path().read_text())
        cells = data.get("cells")
        return cells if isinstance(cells, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_installed(cells: dict) -> None:
    """Atomic: write a temp file in the same directory, then rename over."""
    path = _installed_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump({"schema": 1, "cells": cells}, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ─── Scan ───────────────────────────────────────────────────────────

def _scan_cells() -> list[dict]:
    """Cells on disk under offline_hw: [{lat, lon, bytes}]. Aside dirs are skipped."""
    cells = []
    if not OSM_HW.is_dir():
        return cells

    for lat_dir in sorted(OSM_HW.iterdir()):
        if not lat_dir.is_dir():
            continue
        try:
            lat = int(lat_dir.name)
        except ValueError:
            continue

        for lon_dir in sorted(lat_dir.iterdir()):
            if not lon_dir.is_dir():
                continue
            try:
                lon = int(lon_dir.name)
            except ValueError:
                continue

            size = 0
            for f in lon_dir.rglob("*"):
                if f.is_file():
                    size += f.stat().st_size
            cells.append({"lat": lat, "lon": lon, "bytes": size})

    return cells


def get_downloaded_tiles() -> list[dict]:
    """Cells present in offline_hw: [{lat, lon, size_mb}]."""
    return [{"lat": c["lat"], "lon": c["lon"],
             "size_mb": round(c["bytes"] / (1024 * 1024), 1)} for c in _scan_cells()]


def get_storage_info() -> dict:
    """Storage used by the offline_hw cells (installed.json, tmp and strays are not counted)."""
    cells = _scan_cells()
    total = sum(c["bytes"] for c in cells)
    return {
        "total_mb": round(total / (1024 * 1024), 1),
        "tile_count": len(cells),
    }


def _needs_refresh(installed: str, available: str | None) -> bool:
    """"Refresh all installed" fetches cells with an update or of unknown build.

    Cells already at the manifest's build, not installed, or not offered are skipped.
    """
    return bool(available) and installed != "none" and installed != available


def refresh_candidates() -> list[dict]:
    """The cells "Refresh all installed" fetches: [{lat, lon}]. Empty when offline."""
    return [{"lat": c["lat"], "lon": c["lon"]} for c in get_tiles()["cells"]
            if c["needs_refresh"]]


def get_tiles() -> dict:
    """What the Map Tiles page shows.

    {manifest_build, reachable, cells: [{lat, lon, installed, available_build,
    update_available, needs_refresh, size_mb, download_mb}]}. Lists every cell the manifest
    offers plus every cell on disk, so on-disk cells stay visible (and can be
    deleted) when the manifest is unreachable or does not offer them.

    installed: "none", the build string recorded in installed.json, or
    "unknown" for a cell on disk with no record (hand-made tiles).
    """
    manifest = fetch_manifest()
    records = _load_installed()
    on_disk = {(c["lat"], c["lon"]): c for c in _scan_cells()}

    offered = {}
    if manifest:
        for c in manifest["cells"]:
            offered[(c["lat"], c["lon"])] = c

    cells = []
    for lat, lon in sorted(set(on_disk) | set(offered)):
        disk = on_disk.get((lat, lon))
        entry = offered.get((lat, lon))
        if disk is None:
            installed = "none"
        else:
            rec = records.get(_cell_key(lat, lon))
            build = rec.get("build") if isinstance(rec, dict) else None
            installed = build if isinstance(build, str) and build else "unknown"
        available = manifest["build"] if entry else None
        cells.append({
            "lat": lat,
            "lon": lon,
            "installed": installed,
            "available_build": available,
            "update_available": bool(available) and installed not in ("none", "unknown")
                                and installed != available,
            "needs_refresh": _needs_refresh(installed, available),
            "size_mb": round(disk["bytes"] / (1024 * 1024), 1) if disk else 0,
            "download_mb": round(entry.get("bytes", 0) / (1024 * 1024), 1) if entry else 0,
        })

    return {
        "manifest_build": manifest["build"] if manifest else None,
        "reachable": manifest is not None,
        "cells": cells,
    }


# ─── Download and swap ──────────────────────────────────────────────

def _download_archive(url: str, dst: Path, expect_sha256: str) -> None:
    """Fetch `url` to `dst`, retrying connection/DNS errors, verifying the sha256.

    HTTP errors (404 after a prune) propagate to the caller untouched.
    """
    attempt = 0
    while True:
        h = hashlib.sha256()
        try:
            with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT) as resp, \
                    open(dst, "wb") as f:
                while True:
                    with _state_lock:
                        if _state["cancelled"]:
                            raise DownloadCancelled()
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    h.update(chunk)
                    f.write(chunk)
            break
        except Exception as e:
            if attempt < DOWNLOAD_RETRIES and _is_retryable(e):
                attempt += 1
                logger.warning("Download of %s failed (%s), retry %d/%d",
                               url, e, attempt, DOWNLOAD_RETRIES)
                time.sleep(RETRY_DELAY)
                continue
            raise

    if h.hexdigest() != expect_sha256.lower():
        raise ValueError(f"sha256 mismatch for {url}")


def _check_members(tar: tarfile.TarFile, lat: int, lon: int) -> None:
    """Only regular files and dirs under offline_hw/<lat>/<lon>/ (and its parents)."""
    root = ("offline_hw", str(lat), str(lon))
    for m in tar.getmembers():
        name = m.name
        parts = tuple(p for p in name.split("/") if p not in ("", "."))
        safe = (
            not name.startswith("/")
            and ".." not in parts
            and "\\" not in name
            and (m.isfile() or m.isdir())
        )
        if safe and len(parts) <= len(root):
            # the offline_hw/<lat>/<lon> spine: directories only
            safe = m.isdir() and parts == root[:len(parts)]
        elif safe:
            safe = parts[:len(root)] == root
        if not safe:
            raise ValueError(f"Unsafe tar entry: {name}")


def _extract(tmp_file: Path, work: Path, lat: int, lon: int) -> Path:
    """Extract into `work`; returns the extracted cell dir."""
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    base = work.resolve()
    with tarfile.open(str(tmp_file), "r:gz") as tar:
        _check_members(tar, lat, lon)
        for member in tar.getmembers():
            if not (base / member.name).resolve().is_relative_to(base):
                raise ValueError(f"Unsafe tar entry: {member.name}")
        tar.extractall(path=str(work), filter="data")
    cell = work / "offline_hw" / str(lat) / str(lon)
    if not cell.is_dir():
        raise ValueError(f"Archive has no offline_hw/{lat}/{lon} directory")
    return cell


def _swap_in(new_dir: Path, lat: int, lon: int) -> None:
    """Replace the live cell with `new_dir`, never leaving a half cell.

    live -> .<lon>.old (same filesystem, beside the cell), new -> live, then the
    aside is dropped. A crash between the renames leaves the aside, which
    recover() puts back.
    """
    parent = OSM_HW / str(lat)
    parent.mkdir(parents=True, exist_ok=True)
    live = parent / str(lon)
    aside = parent / f".{lon}.old"

    if aside.exists():          # leftover of a failed earlier swap
        if live.exists():
            shutil.rmtree(aside)
        else:
            os.rename(aside, live)

    had_live = live.exists()
    if had_live:
        os.rename(live, aside)
    try:
        os.rename(new_dir, live)
    except BaseException:
        if had_live:
            os.rename(aside, live)
        raise
    if had_live:
        shutil.rmtree(aside, ignore_errors=True)


def _download_cell(lat: int, lon: int) -> None:
    manifest = fetch_manifest(retries=DOWNLOAD_RETRIES)
    if manifest is None:
        raise RuntimeError("Tile manifest unreachable; cannot download")
    entry = _manifest_entry(manifest, lat, lon)
    if entry is None:
        raise ValueError(f"Cell {lat},{lon} is not offered by build {manifest['build']}")

    OSM_TMP.mkdir(parents=True, exist_ok=True)
    tmp_file = OSM_TMP / f"{lat}_{lon}.tar.gz"
    work = OSM_TMP / f"{lat}_{lon}"

    try:
        url = manifest["base_url"] + entry["file"]
        logger.info("Downloading tile %d,%d (build %s) from %s", lat, lon, manifest["build"], url)
        try:
            _download_archive(url, tmp_file, entry["sha256"])
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            # The build this manifest points at was pruned: look again, once.
            logger.info("Tile %d,%d gone (404), refreshing the manifest", lat, lon)
            manifest = fetch_manifest(force=True, retries=DOWNLOAD_RETRIES)
            entry = manifest and _manifest_entry(manifest, lat, lon)
            if not entry:
                raise
            url = manifest["base_url"] + entry["file"]
            _download_archive(url, tmp_file, entry["sha256"])

        logger.info("Extracting tile %d,%d", lat, lon)
        new_dir = _extract(tmp_file, work, lat, lon)
        os.sync()

        with _swap_lock:
            _swap_in(new_dir, lat, lon)
            records = _load_installed()
            records[_cell_key(lat, lon)] = {"build": manifest["build"], "sha256": entry["sha256"]}
            _save_installed(records)
        logger.info("Tile %d,%d installed (build %s)", lat, lon, manifest["build"])
    finally:
        if tmp_file.exists():
            tmp_file.unlink()
        shutil.rmtree(work, ignore_errors=True)


def download_tile(lat: int, lon: int) -> bool:
    """Download, verify and swap in one cell from the published manifest.

    Returns True on success; raises on failure, leaving the old cell as it was.
    """
    lat, lon = _snap_to_grid(lat, lon)
    try:
        _download_cell(lat, lon)
        return True
    except DownloadCancelled:
        logger.info("Tile %d,%d download cancelled", lat, lon)
        raise
    except Exception as e:
        logger.error("Failed to download tile %d,%d: %s", lat, lon, e)
        raise


def recover() -> None:
    """Startup repair after a crash or power loss mid-refresh.

    For each `.<lon>.old` aside: put it back if its live cell is missing, else
    drop it. Then remove the stale osm/tmp. Call before any download starts.
    """
    if OSM_HW.is_dir():
        for lat_dir in OSM_HW.iterdir():
            if not lat_dir.is_dir():
                continue
            for aside in list(lat_dir.iterdir()):
                m = _ASIDE_RE.match(aside.name)
                if not m or not aside.is_dir():
                    continue
                live = lat_dir / m.group(1)
                if live.exists():
                    shutil.rmtree(aside, ignore_errors=True)
                    logger.info("Dropped leftover %s", aside)
                else:
                    os.rename(aside, live)
                    logger.warning("Restored %s from an interrupted refresh", live)
    if OSM_TMP.exists():
        shutil.rmtree(OSM_TMP, ignore_errors=True)


def download_tiles(tile_list: list[dict]) -> None:
    """Download multiple tiles sequentially with progress tracking.

    Called in a background thread after claim_download() succeeded; the
    cancelled flag is reset by the claim, not here, so a cancel issued before
    the thread got going is still honoured. Updates _state for polling.
    tile_list: [{lat, lon}, ...]
    """
    with _state_lock:
        _state.update(active=True, total=len(tile_list), done=0,
                      current=None, error=None)

    failures = []

    def finish():
        with _state_lock:
            if failures:
                _state["error"] = (
                    f"{len(failures)} of {len(tile_list)} cells failed: "
                    + "; ".join(f"{k} ({msg})" for k, msg in failures))
            _state["active"] = False
            _state["current"] = None

    for tile in tile_list:
        key = f"{tile['lat']},{tile['lon']}"
        with _state_lock:
            if _state["cancelled"]:
                break
            _state["current"] = key

        try:
            download_tile(tile["lat"], tile["lon"])
        except DownloadCancelled:
            break
        except Exception as e:
            # One bad cell must not block the rest; every failure is reported at the end.
            failures.append((key, str(e)))

        with _state_lock:
            _state["done"] += 1

    finish()


def claim_download(total: int) -> bool:
    """Atomically mark a download as active. False if one already is."""
    global _state
    with _state_lock:
        if _state["active"]:
            return False
        _state = {
            "active": True,
            "total": total,
            "done": 0,
            "current": None,
            "error": None,
            "cancelled": False,
        }
        return True


def release_download() -> None:
    """Undo claim_download() when the download could not be started."""
    with _state_lock:
        _state["active"] = False


def cancel_download() -> None:
    """Signal the download thread to stop."""
    with _state_lock:
        _state["cancelled"] = True


def get_progress() -> dict:
    """Return a copy of the current download state."""
    with _state_lock:
        return dict(_state)


def delete_tile(lat: int, lon: int) -> bool:
    """Delete a downloaded cell and its installed.json record."""
    lat, lon = _snap_to_grid(lat, lon)
    tile_dir = OSM_HW / str(lat) / str(lon)

    with _swap_lock:
        records = _load_installed()
        if records.pop(_cell_key(lat, lon), None) is not None:
            _save_installed(records)

        if not tile_dir.is_dir():
            return False

        shutil.rmtree(str(tile_dir))
    logger.info("Deleted tile %d,%d", lat, lon)

    # Clean up empty parent lat directory
    lat_dir = OSM_HW / str(lat)
    if lat_dir.is_dir() and not any(lat_dir.iterdir()):
        lat_dir.rmdir()

    return True
