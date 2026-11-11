"""storage_management fixes: download streaming pieces, cleanup deletions that
keep the store's indexes honest, and the HUD render cache sweep."""

import io
import json
import os
import sys
import tarfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import storage_management as sm
from route_store import RouteStore

STALE = 7 * 3600


def _make_route(tmp_path, local_id, num_segments=2):
    for seg_num in range(num_segments):
        seg_dir = tmp_path / f"{local_id}--{seg_num}"
        seg_dir.mkdir(exist_ok=True)
        (seg_dir / "rlog.zst").write_bytes(os.urandom(256))
        (seg_dir / "qcamera.ts").write_bytes(os.urandom(256))


def _meta(lid, gps_time):
    return {"route_id": lid, "dongle_id": "test123", "gps_time": gps_time,
            "enriched": True, "total_distance_m": 1000.0}


def _make_store(tmp_path, routes, hidden=None):
    (tmp_path / ".route_metadata.json").write_text(json.dumps({
        "hidden_routes": hidden or {}, "preserved_routes": [], "routes": routes}))
    with patch.object(RouteStore, "_detect_dongle_id"), \
         patch.object(RouteStore, "_detect_agnos_version"):
        store = RouteStore(str(tmp_path))
        store._dongle_id = "test123"
        store.scan(force=True)
    return store


def _fake_free(bytes_free):
    usage = type("U", (), {"total": 64 * 1024**3, "used": 64 * 1024**3 - bytes_free, "free": bytes_free})
    return patch("storage_management.shutil.disk_usage", return_value=usage())


@pytest.fixture
def no_caches(tmp_path):
    with patch("config.COD_CACHE_DIR", str(tmp_path / "nocache")), \
         patch("config.COD_HUD_CACHE_DIR", str(tmp_path / "nohud")), \
         patch("handlers.screenshots.SCREENSHOTS_DIR", str(tmp_path / "noshots")):
        yield


# ─── Item 1: streaming pieces ────────────────────────────────────────

class TestDownloadPieces:
    def test_file_list_and_stream_roundtrip(self, mock_store, monkeypatch):
        lid = "00000042--abc123"
        for seg in (0, 1):
            (mock_store.data_dir / f"{lid}--{seg}" / "rlog.zst").write_bytes(os.urandom(50_000))
        files = sm.download_file_list(mock_store, lid, ["rlog", "fcamera"], segments=[1])
        assert [a for _, a in files] == [f"{lid}--1/rlog.zst"]

        monkeypatch.setattr(sm, "DOWNLOAD_CHUNK", 4096)
        chunks = []
        sm.write_download_tar(sm.download_file_list(mock_store, lid, ["rlog"]), chunks.append)
        assert chunks and max(map(len, chunks)) <= 4096
        with tarfile.open(fileobj=io.BytesIO(b"".join(chunks)), mode="r:gz") as tar:
            assert tar.getnames() == [f"{lid}--0/rlog.zst", f"{lid}--1/rlog.zst"]

    def test_no_files_and_unknown_route(self, mock_store):
        assert sm.download_file_list(mock_store, "00000042--abc123", ["ecamera"]) == []
        assert sm.download_file_list(mock_store, "nonexistent--route", ["rlog"]) == []

    def test_send_error_aborts(self, mock_store, monkeypatch):
        lid = "00000042--abc123"
        (mock_store.data_dir / f"{lid}--0" / "rlog.zst").write_bytes(os.urandom(200_000))
        monkeypatch.setattr(sm, "DOWNLOAD_CHUNK", 4096)
        calls = []

        def send(chunk):
            calls.append(len(chunk))
            raise ConnectionResetError("gone")

        with pytest.raises(ConnectionResetError):
            sm.write_download_tar(sm.download_file_list(mock_store, lid, ["rlog"]), send)
        assert len(calls) == 1


# ─── Item 3: cleanup deletions and the store's indexes ───────────────

class TestCleanupIndexes:
    def test_deleted_route_leaves_listing_and_lookups(self, tmp_path, no_caches):
        old, keep = "00000001--aaa111", "00000002--bbb222"
        _make_route(tmp_path, old)
        _make_route(tmp_path, keep)
        store = _make_store(tmp_path, {old: _meta(old, 1.70e9), keep: _meta(keep, 1.71e9)})
        assert store.get_route(old) is not None
        assert store._stats["all"]["routes"] == 2

        with _fake_free(15 * 1024**3), \
             patch.object(sm, "_free_bytes", side_effect=[15 * 1024**3, 15 * 1024**3, 25 * 1024**3,
                                                          25 * 1024**3, 25 * 1024**3]):
            result = sm.run_cleanup(store)

        assert [d["route"] for d in result["deleted"]] == [old]
        assert old not in store._local_id_map
        assert not any(r["_local_id"] == old for r in store._routes.values())
        assert store.get_route(old) is None
        assert store.get_local_id(old) is None
        assert store._stats["all"]["routes"] == 1
        assert store.get_route(keep) is not None

    def test_failed_delete_keeps_state(self, tmp_path):
        lid = "00000001--aaa111"
        _make_route(tmp_path, lid)
        store = _make_store(tmp_path, {lid: _meta(lid, 1.70e9)})
        store.preserve_route(lid)
        with patch("storage_management.shutil.rmtree"):
            assert sm._delete_route_from_disk(store, lid) is False
        assert lid in store._raw
        assert lid in store._metadata
        assert lid in store._preserved
        assert (tmp_path / f"{lid}--0").exists()

    def test_low_space_pass_with_undeletable_routes_drops_nothing(self, tmp_path, no_caches):
        lids = [f"0000000{i}--r{i}" for i in range(1, 4)]
        for lid in lids:
            _make_route(tmp_path, lid)
        store = _make_store(tmp_path, {lid: _meta(lid, 1.70e9 + i) for i, lid in enumerate(lids)})
        with _fake_free(5 * 1024**3), patch("storage_management.shutil.rmtree"):
            result = sm.run_cleanup(store)
        assert result["deleted"] == []
        assert set(lids) <= set(store._metadata)
        saved = json.loads((tmp_path / ".route_metadata.json").read_text())
        assert set(lids) <= set(saved["routes"])

    def test_partial_delete_is_not_success(self, tmp_path):
        lid = "00000001--aaa111"
        _make_route(tmp_path, lid)
        store = _make_store(tmp_path, {lid: _meta(lid, 1.70e9)})
        real_rmtree = sm.shutil.rmtree

        def rmtree_first_only(path, ignore_errors=False):
            if str(path).endswith("--0"):
                real_rmtree(path, ignore_errors=ignore_errors)

        with patch("storage_management.shutil.rmtree", side_effect=rmtree_first_only):
            assert sm._delete_route_from_disk(store, lid) is False
        assert lid in store._metadata


# ─── HUD render cache sweep ──────────────────────────────────────────

def _touch(path: Path, size=0, age=0.0):
    path.write_bytes(b"\0" * size)
    t = time.time() - age
    os.utime(path, (t, t))
    return path


class TestHudCacheCleanup:
    MB = 1024 * 1024

    def test_fresh_partial_is_never_evicted_or_counted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sm, "HUD_CACHE_MAX_BYTES", 10 * self.MB)
        partial = _touch(tmp_path / "d_2026-01-01--10-00-00_0_60_big20.partial.mp4", 20 * self.MB)
        done = _touch(tmp_path / "d_2026-01-01--09-00-00_0_60_big20.mp4", 5 * self.MB, age=60)
        sm._cleanup_hud_cache(str(tmp_path))
        assert partial.exists()
        assert done.exists()

    def test_abandoned_partial_removed(self, tmp_path):
        partial = _touch(tmp_path / "d_x_0_60_big20.partial.mp4", 1000, age=STALE)
        sm._cleanup_hud_cache(str(tmp_path))
        assert not partial.exists()

    def test_preview_kept_while_fresh_removed_when_stale(self, tmp_path):
        preview = _touch(tmp_path / "preview.jpg", 10)
        tmp = _touch(tmp_path / "preview.jpg.tmp", 10)
        sm._cleanup_hud_cache(str(tmp_path))
        assert preview.exists() and tmp.exists()
        _touch(preview, 10, age=STALE)
        _touch(tmp, 10, age=STALE)
        sm._cleanup_hud_cache(str(tmp_path))
        assert not preview.exists() and not tmp.exists()

    def test_stale_status_and_log_swept_regardless_of_cap(self, tmp_path):
        old_status = _touch(tmp_path / "00000042--abc123_0_60.status.json", 10, age=STALE)
        old_log = _touch(tmp_path / "00000042--abc123_0_60.log", 10, age=STALE)
        new_status = _touch(tmp_path / "00000043--abc123_0_60.status.json", 10)
        new_log = _touch(tmp_path / "00000043--abc123_0_60.log", 10)
        sm._cleanup_hud_cache(str(tmp_path))
        assert not old_status.exists() and not old_log.exists()
        assert new_status.exists() and new_log.exists()

    def test_other_tag_renders_deleted_current_kept(self, tmp_path):
        old_a = _touch(tmp_path / "d_x_0_60_drm_f20.mp4", 100)
        old_b = _touch(tmp_path / "d_x_0_60_drm_f10.mp4", 100)
        cur = _touch(tmp_path / "d_x_0_60_big20.mp4", 100)
        sm._cleanup_hud_cache(str(tmp_path))
        assert not old_a.exists() and not old_b.exists()
        assert cur.exists()

    def test_cap_evicts_oldest_finished_first(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sm, "HUD_CACHE_MAX_BYTES", 10 * self.MB)
        oldest = _touch(tmp_path / "d_a_0_60_big20.mp4", 6 * self.MB, age=300)
        middle = _touch(tmp_path / "d_b_0_60_big20.mp4", 6 * self.MB, age=200)
        newest = _touch(tmp_path / "d_c_0_60_big20.mp4", 3 * self.MB, age=100)
        sm._cleanup_hud_cache(str(tmp_path))
        assert not oldest.exists()
        assert middle.exists() and newest.exists()

    def test_tag_matches_hud(self):
        from handlers.hud import RENDER_TAG, _hud_cache_path, _partial_path
        out = _hud_cache_path("d/2026-01-01--10-00-00", 0, 60)
        assert sm._hud_render_tag() == RENDER_TAG
        assert out.name.endswith(f"_{sm._hud_render_tag()}.mp4")
        assert _partial_path(out).name.endswith(".partial.mp4")
