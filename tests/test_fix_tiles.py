"""Regression tests for tile_manager.py and handlers/tiles.py defects."""

import asyncio
import io
import os
import sys
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tile_manager
from tests.tile_fakes import (
  BASE_URL, FakeNet, FakeResp as _FakeResp, add_file, cell_tar, manifest_dict,
  patched_osm, tar_bytes,
)


def _reset_state(**kw):
  with tile_manager._state_lock:
    tile_manager._state = {
      "active": False, "total": 0, "done": 0,
      "current": None, "error": None, "cancelled": False, **kw,
    }


@pytest.fixture(autouse=True)
def _clean_state():
  _reset_state()
  yield
  _reset_state()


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


def _publish(net, cells):
  manifest = manifest_dict(cells)
  net.serve_manifest(manifest)
  net.serve_cells(cells)
  return manifest


# ─── Item 2: tarball extraction must stay inside the OSM directory ──

class TestTileExtractionContainment:
  def test_symlink_member_cannot_write_outside(self, osm, net, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()

    def build(t):
      ti = tarfile.TarInfo("offline_hw/46/120/link")
      ti.type = tarfile.SYMTYPE
      ti.linkname = str(victim)
      t.addfile(ti)
      add_file(t, "offline_hw/46/120/link/owned.txt", b"pwned")

    _publish(net, {(46, 120): tar_bytes(build)})
    with pytest.raises(Exception):
      tile_manager.download_tile(46, 120)

    assert os.listdir(victim) == []

  def test_relative_symlink_escaping_base_is_rejected(self, osm, net, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()

    def build(t):
      ti = tarfile.TarInfo("offline_hw/46/120/up")
      ti.type = tarfile.SYMTYPE
      ti.linkname = "../../../../outside"
      t.addfile(ti)
      add_file(t, "offline_hw/46/120/up/owned.txt", b"pwned")

    _publish(net, {(46, 120): tar_bytes(build)})
    with pytest.raises(Exception):
      tile_manager.download_tile(46, 120)

    assert os.listdir(outside) == []

  def test_normal_tile_extracts(self, osm, net):
    _publish(net, {(46, 120): cell_tar(46, 120, {"data.bin": b"\x00" * 100})})

    assert tile_manager.download_tile(46, 120) is True

    assert (osm / "offline_hw" / "46" / "120" / "data.bin").stat().st_size == 100
    assert not (osm / "tmp" / "46_120.tar.gz").exists()


# ─── Item 9: downloads bounded by a timeout and cancellable mid-tile ─

class TestTileDownloadTimeoutAndCancel:
  def test_download_uses_a_socket_timeout(self, osm, net):
    _publish(net, {(46, 120): cell_tar(46, 120, {"d": b"x"})})

    tile_manager.download_tile(46, 120)

    assert net.kwargs, "download must go through urlopen"
    for args, kwargs in net.kwargs:   # manifest and archive alike
      timeout = kwargs.get("timeout", args[1] if len(args) > 1 else None)
      assert isinstance(timeout, (int, float)) and timeout > 0

  def test_cancel_is_honoured_between_chunks(self, osm, net):
    _reset_state(active=True, total=1)
    _publish(net, {(46, 120): cell_tar(46, 120, {"d": b"x"})})
    chunks = [b"x" * 1024] * 1000

    def cancel_on_first_read(resp):
      if resp.reads == 1:
        tile_manager.cancel_download()

    resp = _FakeResp(chunks=chunks, on_read=cancel_on_first_read)
    net.routes[BASE_URL + "46_120.tar.gz"] = lambda url: resp
    tile_manager.download_tiles([{"lat": 46, "lon": 120}])

    assert resp.reads < 10
    progress = tile_manager.get_progress()
    assert progress["active"] is False
    assert progress["error"] is None
    assert not (osm / "tmp" / "46_120.tar.gz").exists()


class TestTileDownloadSingleFlight:
  @pytest.mark.asyncio
  async def test_two_concurrent_posts_start_one_download(self, client):
    c = await client
    started = []

    class FakeThread:
      def __init__(self, target=None, args=(), daemon=None):
        self.args = args

      def start(self):
        started.append(self.args)

    body = {"tiles": [{"lat": 46, "lon": 120}]}
    with patch("handlers.tiles.threading.Thread", FakeThread):
      r1, r2 = await asyncio.gather(
        c.post("/v1/osm/tiles/download", json=body),
        c.post("/v1/osm/tiles/download", json=body),
      )

    assert sorted([r1.status, r2.status]) == [200, 409]
    assert len(started) == 1
    assert tile_manager.get_progress()["active"] is True

  @pytest.mark.asyncio
  async def test_claim_released_when_thread_start_fails(self, client):
    c = await client

    class BrokenThread:
      def __init__(self, *a, **k):
        pass

      def start(self):
        raise RuntimeError("can't start new thread")

    with patch("handlers.tiles.threading.Thread", BrokenThread):
      resp = await c.post("/v1/osm/tiles/download", json={"tiles": [{"lat": 46, "lon": 120}]})

    assert resp.status >= 500
    assert tile_manager.get_progress()["active"] is False

  @pytest.mark.asyncio
  async def test_claim_released_on_bad_request(self, client):
    c = await client
    resp = await c.post("/v1/osm/tiles/download", json={"tiles": []})
    assert resp.status == 400
    resp = await c.post("/v1/osm/tiles/download", json={"tiles": [{"lat": 1}]})
    assert resp.status == 400
    assert tile_manager.get_progress()["active"] is False


# ─── Item 10: storage figure counts tiles only ──────────────────────

class TestStorageCountsTilesOnly:
  def test_files_outside_offline_dir_are_excluded(self, osm):
    tile = osm / "offline_hw" / "46" / "120"
    tile.mkdir(parents=True)
    (tile / "data.bin").write_bytes(b"\x00" * (1024 * 1024))
    (osm / "stray_binary").write_bytes(b"\x00" * (20 * 1024 * 1024))
    (osm / "backups").mkdir()
    (osm / "backups" / "old_binary").write_bytes(b"\x00" * (20 * 1024 * 1024))
    (osm / "tmp").mkdir()
    (osm / "tmp" / "x.tar.gz").write_bytes(b"\x00" * (5 * 1024 * 1024))

    info = tile_manager.get_storage_info()
    assert info["total_mb"] == 1.0
    assert info["tile_count"] == 1


# ─── Handler shape and startup recovery ─────────────────────────────

class TestTileListHandler:
  @pytest.mark.asyncio
  async def test_list_returns_cells_manifest_build_and_storage(self, client, osm, net):
    c = await client
    _publish(net, {(46, 120): cell_tar(46, 120, {"d": b"x"})})
    (osm / "offline_hw" / "30" / "120").mkdir(parents=True)

    resp = await c.get("/v1/osm/tiles")

    assert resp.status == 200
    body = await resp.json()
    assert body["reachable"] is True
    assert body["manifest_build"] == "2026.12.01"
    assert {(t["lat"], t["lon"]): t["installed"] for t in body["cells"]} == {
      (46, 120): "none", (30, 120): "unknown"}
    assert "total_mb" in body["storage"]

  @pytest.mark.asyncio
  async def test_list_when_manifest_unreachable(self, client, osm, net):
    import urllib.error
    c = await client
    net.routes[tile_manager.MANIFEST_URL] = urllib.error.URLError("no network")
    (osm / "offline_hw" / "30" / "120").mkdir(parents=True)

    resp = await c.get("/v1/osm/tiles")

    assert resp.status == 200
    body = await resp.json()
    assert body["reachable"] is False
    assert [(t["lat"], t["lon"]) for t in body["cells"]] == [(30, 120)]


class TestStartupRecovery:
  @pytest.mark.asyncio
  async def test_server_runs_tile_recovery_on_startup(self, tmp_path):
    import server
    app = server.create_app(str(tmp_path), str(tmp_path / "_static"))
    called = []
    with patch.object(tile_manager, "recover", lambda: called.append(1)):
      for hook in app.on_startup:
        if getattr(hook, "__name__", "") == "_recover_tiles":
          await hook(app)
    assert called == [1]

  @pytest.mark.asyncio
  async def test_recovery_failure_does_not_stop_startup(self, tmp_path):
    import server
    app = server.create_app(str(tmp_path), str(tmp_path / "_static"))

    def boom():
      raise OSError("read-only filesystem")

    with patch.object(tile_manager, "recover", boom):
      hooks = [h for h in app.on_startup if getattr(h, "__name__", "") == "_recover_tiles"]
      assert hooks
      await hooks[0](app)   # must not raise
