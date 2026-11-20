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
  with patch.object(tile_manager, "OSM_BASE", base), \
       patch.object(tile_manager, "OSM_OFFLINE", base / "offline"), \
       patch.object(tile_manager, "OSM_TMP", base / "tmp"):
    yield base


class _FakeResp:
  """Minimal urlopen() response serving `body` in fixed-size chunks."""

  def __init__(self, body=b"", chunks=None, on_read=None):
    self._buf = io.BytesIO(body)
    self._chunks = chunks
    self._on_read = on_read
    self.reads = 0

  def read(self, n=-1):
    self.reads += 1
    if self._on_read:
      self._on_read(self)
    if self._chunks is not None:
      if self.reads > len(self._chunks):
        return b""
      return self._chunks[self.reads - 1]
    return self._buf.read(n)

  def info(self):
    return {}

  def geturl(self):
    return ""

  def close(self):
    pass

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False


def _tar_bytes(build):
  buf = io.BytesIO()
  with tarfile.open(fileobj=buf, mode="w:gz") as t:
    build(t)
  return buf.getvalue()


# ─── Item 2: tarball extraction must stay inside the OSM directory ──

class TestTileExtractionContainment:
  def test_symlink_member_cannot_write_outside(self, osm, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()

    def build(t):
      ti = tarfile.TarInfo("offline/46/120/link")
      ti.type = tarfile.SYMTYPE
      ti.linkname = str(victim)
      t.addfile(ti)
      data = b"pwned"
      ti = tarfile.TarInfo("offline/46/120/link/owned.txt")
      ti.size = len(data)
      t.addfile(ti, io.BytesIO(data))

    body = _tar_bytes(build)
    with patch("urllib.request.urlopen", return_value=_FakeResp(body)), \
         patch("urllib.request.urlretrieve",
               side_effect=lambda url, dst: Path(dst).write_bytes(body)):
      with pytest.raises(Exception):
        tile_manager.download_tile(46, 120)

    assert os.listdir(victim) == []

  def test_relative_symlink_escaping_base_is_rejected(self, osm, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()

    def build(t):
      ti = tarfile.TarInfo("offline/46/120/up")
      ti.type = tarfile.SYMTYPE
      ti.linkname = "../../../../outside"
      t.addfile(ti)
      data = b"pwned"
      ti = tarfile.TarInfo("offline/46/120/up/owned.txt")
      ti.size = len(data)
      t.addfile(ti, io.BytesIO(data))

    body = _tar_bytes(build)
    with patch("urllib.request.urlopen", return_value=_FakeResp(body)), \
         patch("urllib.request.urlretrieve",
               side_effect=lambda url, dst: Path(dst).write_bytes(body)):
      with pytest.raises(Exception):
        tile_manager.download_tile(46, 120)

    assert os.listdir(outside) == []

  def test_normal_tile_extracts(self, osm):
    def build(t):
      data = b"\x00" * 100
      ti = tarfile.TarInfo("offline/46/120/data.bin")
      ti.size = len(data)
      t.addfile(ti, io.BytesIO(data))

    body = _tar_bytes(build)
    with patch("urllib.request.urlopen", return_value=_FakeResp(body)), \
         patch("urllib.request.urlretrieve",
               side_effect=lambda url, dst: Path(dst).write_bytes(body)):
      assert tile_manager.download_tile(46, 120) is True

    assert (osm / "offline" / "46" / "120" / "data.bin").stat().st_size == 100
    assert not (osm / "tmp" / "46_120.tar.gz").exists()


# ─── Item 9: downloads bounded by a timeout and cancellable mid-tile ─

class TestTileDownloadTimeoutAndCancel:
  def test_download_uses_a_socket_timeout(self, osm):
    def build(t):
      ti = tarfile.TarInfo("offline/46/120/d")
      ti.size = 1
      t.addfile(ti, io.BytesIO(b"x"))

    body = _tar_bytes(build)
    calls = []

    def fake_urlopen(url, *args, **kwargs):
      calls.append((args, kwargs))
      return _FakeResp(body)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
      tile_manager.download_tile(46, 120)

    assert calls, "download must go through urlopen"
    args, kwargs = calls[0]
    timeout = kwargs.get("timeout", args[1] if len(args) > 1 else None)
    assert isinstance(timeout, (int, float)) and timeout > 0

  def test_cancel_is_honoured_between_chunks(self, osm):
    _reset_state(active=True, total=1)
    chunks = [b"x" * 1024] * 1000

    def cancel_on_first_read(resp):
      if resp.reads == 1:
        tile_manager.cancel_download()

    resp = _FakeResp(chunks=chunks, on_read=cancel_on_first_read)
    with patch("urllib.request.urlopen", return_value=resp):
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
    tile = osm / "offline" / "46" / "120"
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
