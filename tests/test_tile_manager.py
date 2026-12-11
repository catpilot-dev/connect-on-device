"""Tests for tile_manager.py — OSM tile management functions."""

import sys
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tile_manager
from tile_manager import (
    _snap_to_grid,
    cancel_download,
    delete_tile,
    get_downloaded_tiles,
    get_progress,
    get_storage_info,
)


# ─── _snap_to_grid ──────────────────────────────────────────────────

class TestSnapToGrid:
    def test_even_values_unchanged(self):
        assert _snap_to_grid(30, 120) == (30, 120)

    def test_odd_values_snapped_down(self):
        assert _snap_to_grid(31, 121) == (30, 120)

    def test_negative_values(self):
        assert _snap_to_grid(-33, -117) == (-34, -118)

    def test_zero(self):
        assert _snap_to_grid(0, 0) == (0, 0)

    def test_one(self):
        assert _snap_to_grid(1, 1) == (0, 0)

    def test_large_values(self):
        assert _snap_to_grid(89, 179) == (88, 178)


# ─── get_downloaded_tiles ───────────────────────────────────────────

class TestGetDownloadedTiles:
    def test_empty_when_no_dir(self, tmp_path):
        with patch.object(tile_manager, "OSM_HW", tmp_path / "nonexistent"):
            tiles = get_downloaded_tiles()
            assert tiles == []

    def test_finds_tiles(self, tmp_path):
        offline = tmp_path / "offline_hw"
        # Create tile structure: offline/30/120/data.pbf
        tile_dir = offline / "30" / "120"
        tile_dir.mkdir(parents=True)
        (tile_dir / "data.pbf").write_bytes(b"\x00" * 1024)

        with patch.object(tile_manager, "OSM_HW", offline):
            tiles = get_downloaded_tiles()
            assert len(tiles) == 1
            assert tiles[0]["lat"] == 30
            assert tiles[0]["lon"] == 120
            assert tiles[0]["size_mb"] >= 0

    def test_ignores_non_numeric_dirs(self, tmp_path):
        offline = tmp_path / "offline_hw"
        (offline / "readme").mkdir(parents=True)
        (offline / "30" / "abc").mkdir(parents=True)

        with patch.object(tile_manager, "OSM_HW", offline):
            tiles = get_downloaded_tiles()
            assert tiles == []

    def test_multiple_tiles(self, tmp_path):
        offline = tmp_path / "offline_hw"
        for lat, lon in [(30, 120), (30, 122), (32, 120)]:
            d = offline / str(lat) / str(lon)
            d.mkdir(parents=True)
            (d / "data.pbf").write_bytes(b"\x00" * 512)

        with patch.object(tile_manager, "OSM_HW", offline):
            tiles = get_downloaded_tiles()
            assert len(tiles) == 3
            lats = {t["lat"] for t in tiles}
            assert lats == {30, 32}


# ─── get_storage_info ────────────────────────────────────────────────

class TestGetStorageInfo:
    def test_no_dir(self, tmp_path):
        with patch.object(tile_manager, "OSM_BASE", tmp_path / "nonexistent"), \
             patch.object(tile_manager, "OSM_HW", tmp_path / "nonexistent" / "offline_hw"):
            info = get_storage_info()
            assert info["total_mb"] == 0
            assert info["tile_count"] == 0

    def test_with_tiles(self, tmp_path):
        base = tmp_path / "osm"
        offline = base / "offline_hw"
        tile_dir = offline / "30" / "120"
        tile_dir.mkdir(parents=True)
        # Use 2MB to ensure non-zero after rounding
        (tile_dir / "data.pbf").write_bytes(b"\x00" * (2 * 1024 * 1024))

        with patch.object(tile_manager, "OSM_BASE", base), \
             patch.object(tile_manager, "OSM_HW", offline):
            info = get_storage_info()
            assert info["total_mb"] > 0
            assert info["tile_count"] == 1


# ─── delete_tile ─────────────────────────────────────────────────────

class TestDeleteTile:
    def test_delete_existing_tile(self, tmp_path):
        offline = tmp_path / "offline_hw"
        tile_dir = offline / "30" / "120"
        tile_dir.mkdir(parents=True)
        (tile_dir / "data.pbf").write_bytes(b"\x00")

        with patch.object(tile_manager, "OSM_HW", offline):
            result = delete_tile(30, 120)
            assert result is True
            assert not tile_dir.exists()

    def test_delete_nonexistent_tile(self, tmp_path):
        offline = tmp_path / "offline_hw"
        offline.mkdir(parents=True)

        with patch.object(tile_manager, "OSM_HW", offline):
            result = delete_tile(30, 120)
            assert result is False

    def test_delete_snaps_to_grid(self, tmp_path):
        offline = tmp_path / "offline_hw"
        tile_dir = offline / "30" / "120"
        tile_dir.mkdir(parents=True)
        (tile_dir / "data.pbf").write_bytes(b"\x00")

        with patch.object(tile_manager, "OSM_HW", offline):
            # 31 snaps to 30, 121 snaps to 120
            result = delete_tile(31, 121)
            assert result is True
            assert not tile_dir.exists()

    def test_cleans_empty_parent(self, tmp_path):
        offline = tmp_path / "offline_hw"
        tile_dir = offline / "30" / "120"
        tile_dir.mkdir(parents=True)
        (tile_dir / "data.pbf").write_bytes(b"\x00")

        with patch.object(tile_manager, "OSM_HW", offline):
            delete_tile(30, 120)
            # Parent lat dir should be cleaned up when empty
            assert not (offline / "30").exists()


# ─── get_progress / cancel_download ──────────────────────────────────

class TestDownloadState:
    def test_initial_state(self):
        # Reset module state
        with tile_manager._state_lock:
            tile_manager._state = {
                "active": False, "total": 0, "done": 0,
                "current": None, "error": None, "cancelled": False,
            }

        progress = get_progress()
        assert progress["active"] is False
        assert progress["total"] == 0
        assert progress["done"] == 0
        assert progress["current"] is None
        assert progress["error"] is None
        assert progress["cancelled"] is False

    def test_cancel_sets_flag(self):
        with tile_manager._state_lock:
            tile_manager._state = {
                "active": True, "total": 5, "done": 2,
                "current": "30,120", "error": None, "cancelled": False,
            }

        cancel_download()
        progress = get_progress()
        assert progress["cancelled"] is True

    def test_progress_returns_copy(self):
        progress1 = get_progress()
        progress2 = get_progress()
        assert progress1 is not progress2


# ─── Published manifest and per-cell swap ───────────────────────────

import hashlib
import io
import json
import os
import socket
import tarfile
import urllib.error

import pytest

from tests.tile_fakes import (
    BASE_URL, MANIFEST_URL, FakeNet, add_file, cell_tar, http_error,
    manifest_dict, patched_osm, tar_bytes, write_cell,
)

@pytest.fixture(autouse=True)
def _reset_download_state():
    """TestDownloadState leaves the cancel flag set; downloads honour it."""
    def reset():
        with tile_manager._state_lock:
            tile_manager._state = {
                "active": False, "total": 0, "done": 0,
                "current": None, "error": None, "cancelled": False,
            }
    reset()
    yield
    reset()


OLD = {"1_1": b"old tile"}
NEW = {"1_1": b"new tile", "2_2": b"second"}


@pytest.fixture
def osm(tmp_path):
    base = tmp_path / "osm"
    base.mkdir()
    with patched_osm(base):
        yield base


@pytest.fixture
def net():
    n = FakeNet()
    with patch("urllib.request.urlopen", n):
        yield n


def _publish(net, cells, **kw):
    manifest = manifest_dict(cells, **kw)
    net.serve_manifest(manifest)
    net.serve_cells(cells, base_url=manifest["base_url"])
    return manifest


def _installed(osm):
    return json.loads((osm / "offline_hw" / "installed.json").read_text())


def _cell(tiles, lat, lon):
    return next(c for c in tiles["cells"] if (c["lat"], c["lon"]) == (lat, lon))


class TestManifest:
    def test_manifest_cached(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        first = tile_manager.fetch_manifest()
        assert first["build"] == "2026.12.01"
        tile_manager.fetch_manifest()
        assert net.count(MANIFEST_URL) == 1
        tile_manager.fetch_manifest(force=True)
        assert net.count(MANIFEST_URL) == 2

    def test_manifest_cache_expires_after_ttl(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        with patch.object(tile_manager.time, "monotonic", return_value=1000.0):
            tile_manager.fetch_manifest()
        with patch.object(tile_manager.time, "monotonic", return_value=1000.0 + 599):
            tile_manager.fetch_manifest()
        assert net.count(MANIFEST_URL) == 1
        with patch.object(tile_manager.time, "monotonic", return_value=1000.0 + 601):
            tile_manager.fetch_manifest()
        assert net.count(MANIFEST_URL) == 2

    def test_unreachable_returns_none(self, osm, net):
        net.routes[MANIFEST_URL] = urllib.error.URLError(socket.gaierror(-2, "dns"))
        assert tile_manager.fetch_manifest() is None

    def test_garbage_manifest_returns_none(self, osm, net):
        net.routes[MANIFEST_URL] = b"<html>not json</html>"
        assert tile_manager.fetch_manifest() is None
        net.routes[MANIFEST_URL] = json.dumps({"schema": 2, "cells": []}).encode()
        assert tile_manager.fetch_manifest(force=True) is None

    def test_manifest_unreachable_lists_installed(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        (osm / "offline_hw" / "installed.json").write_text(
            json.dumps({"cells": {"30_120": {"build": "2026.11.01"}}}))
        net.routes[MANIFEST_URL] = urllib.error.URLError(socket.gaierror(-2, "dns"))

        tiles = tile_manager.get_tiles()

        assert tiles["reachable"] is False
        assert tiles["manifest_build"] is None
        assert len(tiles["cells"]) == 1
        c = tiles["cells"][0]
        assert (c["lat"], c["lon"]) == (30, 120)
        assert c["installed"] == "2026.11.01"
        assert c["available_build"] is None
        assert c["update_available"] is False


class TestGetTiles:
    def test_lists_manifest_cells_plus_on_disk_cells(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW), (32, 120): cell_tar(32, 120, NEW)})
        write_cell(osm, 40, 100, OLD)  # on disk, not offered

        tiles = tile_manager.get_tiles()

        assert tiles["reachable"] is True
        assert tiles["manifest_build"] == "2026.12.01"
        assert {(c["lat"], c["lon"]) for c in tiles["cells"]} == {(30, 120), (32, 120), (40, 100)}
        assert _cell(tiles, 30, 120)["installed"] == "none"
        assert _cell(tiles, 30, 120)["available_build"] == "2026.12.01"
        assert _cell(tiles, 40, 100)["available_build"] is None

    def test_on_disk_without_record_is_unknown(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        write_cell(osm, 30, 120, OLD)  # hand-made tile: no installed.json at all

        c = _cell(tile_manager.get_tiles(), 30, 120)

        assert c["installed"] == "unknown"
        assert c["size_mb"] >= 0

    def test_update_available_flag(self, osm, net):
        cells = {(30, 120): cell_tar(30, 120, NEW), (32, 120): cell_tar(32, 120, NEW),
                 (34, 120): cell_tar(34, 120, NEW), (36, 120): cell_tar(36, 120, NEW)}
        _publish(net, cells)
        for lat in (30, 32, 34):
            write_cell(osm, lat, 120, OLD)
        (osm / "offline_hw" / "installed.json").write_text(json.dumps({"cells": {
            "30_120": {"build": "2026.11.01"},   # older -> update
            "32_120": {"build": "2026.12.01"},   # current -> no update
        }}))                                     # 34: on disk, no record -> unknown

        tiles = tile_manager.get_tiles()

        assert _cell(tiles, 30, 120)["update_available"] is True
        assert _cell(tiles, 32, 120)["update_available"] is False
        assert _cell(tiles, 34, 120)["installed"] == "unknown"
        assert _cell(tiles, 34, 120)["update_available"] is False
        assert _cell(tiles, 36, 120)["installed"] == "none"
        assert _cell(tiles, 36, 120)["update_available"] is False

    def test_corrupt_installed_json_means_unknown(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        write_cell(osm, 30, 120, OLD)
        (osm / "offline_hw" / "installed.json").write_text("{not json")
        assert _cell(tile_manager.get_tiles(), 30, 120)["installed"] == "unknown"


class TestDownloadAndSwap:
    def test_download_verifies_sha_and_swaps(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})

        assert tile_manager.download_tile(30, 120) is True

        cell = osm / "offline_hw" / "30" / "120"
        assert (cell / "1_1").read_bytes() == b"new tile"
        assert (cell / "2_2").read_bytes() == b"second"
        assert not (osm / "offline_hw" / "30" / ".120.old").exists()
        assert not list((osm / "tmp").glob("*")) if (osm / "tmp").exists() else True
        assert _installed(osm)["cells"]["30_120"]["build"] == "2026.12.01"
        assert _cell(tile_manager.get_tiles(), 30, 120)["installed"] == "2026.12.01"

    def test_fresh_cell_without_a_live_dir(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        assert tile_manager.download_tile(31, 121) is True   # snaps to 30,120
        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"new tile"

    def test_bad_sha_keeps_old_cell(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        good = cell_tar(30, 120, NEW)
        manifest = _publish(net, {(30, 120): good})
        # truncated in transit: sha no longer matches the manifest
        net.routes[BASE_URL + "30_120.tar.gz"] = good[:-20]

        with pytest.raises(ValueError, match="sha256"):
            tile_manager.download_tile(30, 120)

        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"old tile"
        assert not (osm / "offline_hw" / "30" / ".120.old").exists()
        assert not (osm / "tmp" / "30_120.tar.gz").exists()
        assert not (osm / "offline_hw" / "installed.json").exists()

    @pytest.mark.parametrize("member", [
        "offline_hw/../../evil.txt",
        "/etc/evil.txt",
        "offline_hw/30/120/../../../evil.txt",
        "offline/30/120/1_1",           # the old pfeifer layout
        "elsewhere/30/120/1_1",
        "offline_hw/32/120/1_1",        # another cell's data
    ])
    def test_unsafe_path_rejected(self, osm, net, member):
        write_cell(osm, 30, 120, OLD)

        def build(t):
            add_file(t, "offline_hw/30/120/1_1", b"fine")
            add_file(t, member, b"pwned")

        _publish(net, {(30, 120): tar_bytes(build)})   # sha matches: only the path is bad

        with pytest.raises(ValueError, match="[Uu]nsafe"):
            tile_manager.download_tile(30, 120)

        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"old tile"
        assert not (osm.parent / "evil.txt").exists()
        assert not (osm / "evil.txt").exists()

    def test_link_member_rejected(self, osm, net, tmp_path):
        victim = tmp_path / "victim"
        victim.mkdir()

        def build(t):
            ti = tarfile.TarInfo("offline_hw/30/120/link")
            ti.type = tarfile.SYMTYPE
            ti.linkname = str(victim)
            t.addfile(ti)
            add_file(t, "offline_hw/30/120/link/owned.txt", b"pwned")

        _publish(net, {(30, 120): tar_bytes(build)})
        with pytest.raises(ValueError, match="[Uu]nsafe"):
            tile_manager.download_tile(30, 120)
        assert os.listdir(victim) == []

    def test_archive_without_the_cell_dir_is_rejected(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        _publish(net, {(30, 120): tar_bytes(lambda t: add_file(t, "offline_hw/readme", b"x"))})
        with pytest.raises(ValueError):
            tile_manager.download_tile(30, 120)
        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"old tile"

    def test_cell_not_in_manifest(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        with pytest.raises(ValueError, match="not offered"):
            tile_manager.download_tile(40, 100)

    def test_manifest_unreachable_fails_download_cleanly(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        net.routes[MANIFEST_URL] = urllib.error.URLError(socket.gaierror(-2, "dns"))
        with pytest.raises(RuntimeError, match="manifest"):
            tile_manager.download_tile(30, 120)
        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"old tile"

    def test_swap_is_atomic_and_tmp_cleaned(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        real_rename = os.rename
        renames = []

        def failing_second(src, dst, *a, **k):
            renames.append((str(src), str(dst)))
            if len(renames) == 2:
                raise OSError("disk went away")
            return real_rename(src, dst, *a, **k)

        with patch.object(tile_manager.os, "rename", failing_second):
            with pytest.raises(OSError):
                tile_manager.download_tile(30, 120)

        # live was moved aside, new could not be put in: old cell must be back
        cell = osm / "offline_hw" / "30" / "120"
        assert (cell / "1_1").read_bytes() == b"old tile"
        assert not (cell / "2_2").exists()
        assert not (osm / "offline_hw" / "30" / ".120.old").exists()
        assert not (osm / "tmp" / "30_120").exists()
        assert renames[0][0].endswith(os.path.join("30", "120"))
        assert renames[0][1].endswith(os.path.join("30", ".120.old"))

        # a stale tmp left by a killed process is removed at the next start
        (osm / "tmp" / "30_120" / "offline_hw").mkdir(parents=True)
        tile_manager.recover()
        assert not (osm / "tmp").exists()

    def test_sync_happens_before_first_rename(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        order = []
        real_rename = os.rename
        with patch.object(tile_manager.os, "sync", lambda: order.append("sync")), \
             patch.object(tile_manager.os, "rename",
                          lambda s, d, *a, **k: (order.append("rename"), real_rename(s, d))[1]):
            tile_manager.download_tile(30, 120)
        assert order[0] == "sync"
        assert order.count("rename") == 2

    def test_retry_on_dns_error(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        url = BASE_URL + "30_120.tar.gz"
        good = net.routes[url]
        dns = urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
        net.routes[url] = [dns, ConnectionResetError("reset"), good]

        assert tile_manager.download_tile(30, 120) is True
        assert net.count(url) == 3

    def test_gives_up_after_two_retries(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        url = BASE_URL + "30_120.tar.gz"
        net.routes[url] = urllib.error.URLError(socket.gaierror(-3, "dns"))

        with pytest.raises(urllib.error.URLError):
            tile_manager.download_tile(30, 120)
        assert net.count(url) == 3

    def test_404_refetches_manifest_once(self, osm, net):
        old_base = "https://example.test/osm-hw-2026.11.01/"
        old_cells = {(30, 120): cell_tar(30, 120, OLD)}
        net.serve_manifest(manifest_dict(old_cells, build="2026.11.01", base_url=old_base))
        assert tile_manager.fetch_manifest()["build"] == "2026.11.01"   # cached
        # the old release was pruned and a new build went live
        new_cells = {(30, 120): cell_tar(30, 120, NEW)}
        _publish(net, new_cells)
        assert net.count(MANIFEST_URL) == 1

        assert tile_manager.download_tile(30, 120) is True

        assert net.count(MANIFEST_URL) == 2          # exactly one refresh
        assert net.count(old_base + "30_120.tar.gz") == 1   # no hammering the dead URL
        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"new tile"
        assert _installed(osm)["cells"]["30_120"]["build"] == "2026.12.01"

    def test_persistent_404_refetches_once_then_fails(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        del net.routes[BASE_URL + "30_120.tar.gz"]   # manifest points at nothing

        with pytest.raises(urllib.error.HTTPError):
            tile_manager.download_tile(30, 120)

        assert net.count(MANIFEST_URL) == 2
        assert net.count(BASE_URL + "30_120.tar.gz") == 2


class TestRecover:
    def test_crash_between_renames_restores_old_cell(self, osm):
        # live renamed aside, new not yet in place, then the process died
        aside = osm / "offline_hw" / "30" / ".120.old"
        aside.mkdir(parents=True)
        (aside / "1_1").write_bytes(b"old tile")
        (osm / "tmp" / "30_120" / "offline_hw" / "30" / "120").mkdir(parents=True)

        tile_manager.recover()

        live = osm / "offline_hw" / "30" / "120"
        assert (live / "1_1").read_bytes() == b"old tile"
        assert not aside.exists()
        assert not (osm / "tmp").exists()

    def test_crash_after_second_rename_drops_aside(self, osm):
        write_cell(osm, 30, 120, {"1_1": b"new tile"})
        aside = osm / "offline_hw" / "30" / ".120.old"
        aside.mkdir()
        (aside / "1_1").write_bytes(b"old tile")

        tile_manager.recover()

        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"new tile"
        assert not aside.exists()

    def test_recover_with_nothing_to_do(self, osm):
        tile_manager.recover()   # no offline_hw, no tmp: must not raise
        write_cell(osm, 30, 120, OLD)
        tile_manager.recover()
        assert (osm / "offline_hw" / "30" / "120" / "1_1").exists()

    def test_recover_leaves_legacy_offline_folder_alone(self, osm):
        legacy = osm / "offline" / "30" / "120"
        legacy.mkdir(parents=True)
        (legacy / "x").write_bytes(b"pfeifer")
        tile_manager.recover()
        assert (legacy / "x").read_bytes() == b"pfeifer"


class TestDeleteRecord:
    def test_delete_updates_installed_json(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW), (32, 120): cell_tar(32, 120, NEW)})
        tile_manager.download_tile(30, 120)
        tile_manager.download_tile(32, 120)
        assert set(_installed(osm)["cells"]) == {"30_120", "32_120"}

        assert tile_manager.delete_tile(30, 120) is True

        assert not (osm / "offline_hw" / "30" / "120").exists()
        assert set(_installed(osm)["cells"]) == {"32_120"}
        assert (osm / "offline_hw" / "32" / "120" / "1_1").exists()

    def test_delete_does_not_touch_legacy_offline_folder(self, osm):
        write_cell(osm, 30, 120, OLD)
        legacy = osm / "offline" / "30" / "120"
        legacy.mkdir(parents=True)
        (legacy / "x").write_bytes(b"pfeifer")
        tile_manager.delete_tile(30, 120)
        assert (legacy / "x").exists()


class TestPfeiferRemoved:
    def test_no_pfeifer_url_or_offline_scan(self):
        assert not hasattr(tile_manager, "TILE_URL")
        assert not hasattr(tile_manager, "OSM_OFFLINE")
        assert "map-data.pfeifer.dev" not in Path(tile_manager.__file__).read_text()

    def test_legacy_offline_dir_is_not_listed(self, osm, net):
        legacy = osm / "offline" / "30" / "120"
        legacy.mkdir(parents=True)
        (legacy / "x").write_bytes(b"pfeifer")
        _publish(net, {(32, 120): cell_tar(32, 120, NEW)})
        tiles = tile_manager.get_tiles()
        assert {(c["lat"], c["lon"]) for c in tiles["cells"]} == {(32, 120)}
        assert tile_manager.get_storage_info()["tile_count"] == 0


# ─── Refresh all installed, and batches ─────────────────────────────

class TestRefreshInstalled:
    def test_refresh_skips_up_to_date_cells(self, osm, net):
        cells = {(lat, 120): cell_tar(lat, 120, NEW) for lat in (30, 32, 34, 36, 38)}
        _publish(net, cells)
        for lat in (30, 32, 34, 36):
            write_cell(osm, lat, 120, OLD)
        (osm / "offline_hw" / "installed.json").write_text(json.dumps({"cells": {
            "30_120": {"build": "2026.12.01"},   # current: skipped
            "32_120": {"build": "2026.11.01"},   # update available: refreshed
            "34_120": {"build": "2026.12.01"},   # current: skipped
            # 36_120: on disk, no record -> unknown: refreshed
        }}))                                     # 38_120: not installed: not a refresh

        tiles = tile_manager.get_tiles()
        flagged = {(c["lat"], c["lon"]) for c in tiles["cells"] if c["needs_refresh"]}
        assert flagged == {(32, 120), (36, 120)}
        assert tile_manager.refresh_candidates() == [
            {"lat": 32, "lon": 120}, {"lat": 36, "lon": 120}]

    def test_refresh_skips_installed_cells_the_build_does_not_offer(self, osm, net):
        _publish(net, {(30, 120): cell_tar(30, 120, NEW)})
        write_cell(osm, 40, 100, OLD)   # on disk, not offered
        assert tile_manager.refresh_candidates() == []

    def test_refresh_candidates_empty_when_manifest_unreachable(self, osm, net):
        write_cell(osm, 30, 120, OLD)
        net.routes[MANIFEST_URL] = urllib.error.URLError("offline")
        assert tile_manager.refresh_candidates() == []


class TestBatch:
    def _three_cells(self, osm, net):
        cells = {(lat, 120): cell_tar(lat, 120, NEW) for lat in (30, 32, 34)}
        _publish(net, cells)
        return cells

    def test_batch_continues_after_failure_and_reports_all(self, osm, net):
        cells = self._three_cells(osm, net)
        write_cell(osm, 30, 120, OLD)
        net.routes[BASE_URL + "30_120.tar.gz"] = cells[(30, 120)][:-20]   # sha mismatch
        net.routes[BASE_URL + "34_120.tar.gz"] = http_error(BASE_URL + "34_120.tar.gz", 500)

        tile_manager.download_tiles([{"lat": 30, "lon": 120}, {"lat": 32, "lon": 120},
                                     {"lat": 34, "lon": 120}])

        p = tile_manager.get_progress()
        assert p["active"] is False
        assert p["done"] == 3                 # every cell was attempted
        assert p["error"].startswith("2 of 3 cells failed: ")
        assert "30,120 (" in p["error"] and "sha256" in p["error"]
        assert "34,120 (" in p["error"]
        assert "32,120" not in p["error"]
        # the good cell was installed, the failed one kept its old data
        assert (osm / "offline_hw" / "32" / "120" / "1_1").read_bytes() == b"new tile"
        assert (osm / "offline_hw" / "30" / "120" / "1_1").read_bytes() == b"old tile"

    def test_batch_without_failures_has_no_error(self, osm, net):
        self._three_cells(osm, net)
        tile_manager.download_tiles([{"lat": 30, "lon": 120}, {"lat": 32, "lon": 120}])
        p = tile_manager.get_progress()
        assert p["error"] is None and p["done"] == 2 and p["active"] is False

    def test_cancel_still_stops_batch(self, osm, net):
        cells = self._three_cells(osm, net)
        n = {"calls": 0}
        real = tile_manager.download_tile

        def cancel_after_first(lat, lon):
            n["calls"] += 1
            result = real(lat, lon)
            tile_manager.cancel_download()
            return result

        with patch.object(tile_manager, "download_tile", cancel_after_first):
            tile_manager.download_tiles([{"lat": 30, "lon": 120}, {"lat": 32, "lon": 120},
                                         {"lat": 34, "lon": 120}])

        assert n["calls"] == 1
        p = tile_manager.get_progress()
        assert p["active"] is False
        assert (osm / "offline_hw" / "30" / "120").exists()
        assert not (osm / "offline_hw" / "32" / "120").exists()

    def test_cancel_after_a_failure_stops_and_keeps_the_failure(self, osm, net):
        cells = self._three_cells(osm, net)
        net.routes[BASE_URL + "30_120.tar.gz"] = cells[(30, 120)][:-20]
        real = tile_manager.download_tile
        n = {"calls": 0}

        def wrapped(lat, lon):
            n["calls"] += 1
            try:
                return real(lat, lon)
            finally:
                tile_manager.cancel_download()

        with patch.object(tile_manager, "download_tile", wrapped):
            tile_manager.download_tiles([{"lat": 30, "lon": 120}, {"lat": 32, "lon": 120}])

        assert n["calls"] == 1
        p = tile_manager.get_progress()
        assert p["active"] is False
        assert p["error"].startswith("1 of 2 cells failed: 30,120")
