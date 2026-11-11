"""Regression tests for handlers/updates.py and handlers/software.py defects."""

import errno
import io
import os
import shutil
import sys
import tarfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from handlers import updates as updates_module
from handlers.updates import _apply_cod_update, _check_cod_release


@pytest.fixture(autouse=True)
def _clear_cache():
  updates_module._cache["result"] = None
  updates_module._cache["timestamp"] = 0
  yield
  updates_module._cache["result"] = None
  updates_module._cache["timestamp"] = 0


def _session_returning(resp):
  """aiohttp.ClientSession() stand-in whose get() yields resp; records URLs."""
  session = AsyncMock()
  session.urls = []

  def get(url, *a, **k):
    session.urls.append(url)
    return AsyncMock(__aenter__=AsyncMock(return_value=resp),
                     __aexit__=AsyncMock(return_value=False))

  session.get = MagicMock(side_effect=get)
  ctx = AsyncMock(__aenter__=AsyncMock(return_value=session),
                  __aexit__=AsyncMock(return_value=False))
  return session, ctx


def _releases_resp(releases):
  resp = AsyncMock()
  resp.status = 200
  resp.json = AsyncMock(return_value=releases)
  return resp


ASSET = {'name': 'cod-v1.0.0-2026.01.15.tar.gz',
         'browser_download_url': 'https://example.com/cod-v1.0.0-2026.01.15.tar.gz'}


# ─── Item 4: release with "body": null ──────────────────────────────

class TestNullReleaseBody:
  @pytest.mark.asyncio
  async def test_null_body_does_not_crash(self):
    rel = {'tag_name': 'v1.0.0-2026.01.15', 'body': None, 'assets': [ASSET]}
    _, ctx = _session_returning(_releases_resp([rel]))
    with patch("handlers.updates._read_local_version", return_value="1.0.0"), \
         patch("aiohttp.ClientSession", return_value=ctx):
      result = await _check_cod_release()
    assert result['available'] is True
    assert result['summary'] == ''

  @pytest.mark.asyncio
  async def test_check_endpoint_returns_200(self, client):
    c = await client
    rel = {'tag_name': 'v1.0.0-2026.01.15', 'body': None, 'assets': [ASSET]}
    _, ctx = _session_returning(_releases_resp([rel]))
    with patch("handlers.updates._read_local_version", return_value="1.0.0"), \
         patch("handlers.updates._check_plugins", return_value=None), \
         patch("aiohttp.ClientSession", return_value=ctx):
      resp = await c.get("/v1/updates/check")
    assert resp.status == 200


# ─── Item 5: no release asset → no update, never the source tarball ─

class TestMissingReleaseAsset:
  @pytest.mark.asyncio
  @pytest.mark.parametrize("assets", [[], None, [{'name': 'notes.txt', 'browser_download_url': 'x'}]])
  async def test_no_asset_means_no_update(self, assets):
    rel = {'tag_name': 'v1.0.0-2026.01.15', 'body': 'x', 'assets': assets,
           'tarball_url': 'https://api.github.com/repos/x/y/tarball/v1.0.0-2026.01.15'}
    _, ctx = _session_returning(_releases_resp([rel]))
    with patch("handlers.updates._read_local_version", return_value="1.0.0"), \
         patch("aiohttp.ClientSession", return_value=ctx):
      result = await _check_cod_release()
    assert result['available'] is False
    assert result.get('download_url') != rel['tarball_url']


# ─── Item 6: release list paging ────────────────────────────────────

class TestReleasePaging:
  @pytest.mark.asyncio
  async def test_requests_100_releases_per_page(self):
    session, ctx = _session_returning(_releases_resp([]))
    with patch("handlers.updates._read_local_version", return_value="1.0.0"), \
         patch("aiohttp.ClientSession", return_value=ctx):
      await _check_cod_release()
    assert session.urls and 'per_page=100' in session.urls[0]


# ─── Item 3: self-update apply ──────────────────────────────────────

def _release_tarball(files, links=()):
  """gzip tarball with files {relpath: bytes} under connect-on-device/."""
  buf = io.BytesIO()
  with tarfile.open(fileobj=buf, mode='w:gz') as tar:
    for name, target in links:
      ti = tarfile.TarInfo(f"connect-on-device/{name}")
      ti.type = tarfile.SYMTYPE
      ti.linkname = target
      tar.addfile(ti)
    for name, data in files.items():
      ti = tarfile.TarInfo(f"connect-on-device/{name}")
      ti.size = len(data)
      tar.addfile(ti, io.BytesIO(data))
  return buf.getvalue()


def _download_returning(tarball_bytes):
  resp = AsyncMock()
  resp.status = 200
  resp.read = AsyncMock(return_value=tarball_bytes)
  _, ctx = _session_returning(resp)
  return patch("aiohttp.ClientSession", return_value=ctx)


NEW_RELEASE = {
  'VERSION': b'1.2.0\n',
  'server.py': b'# new server\n',
  'handlers/__init__.py': b'',
  'handlers/a.py': b'# new a\n',
  'handlers/b.py': b'# new b\n',
}


def _snapshot(root):
  out = {}
  for p in sorted(Path(root).rglob('*')):
    rel = str(p.relative_to(root))
    out[rel] = p.read_bytes() if p.is_file() else None
  return out


@pytest.fixture
def cod_dir(tmp_path):
  d = tmp_path / "cod"
  (d / "handlers").mkdir(parents=True)
  (d / "VERSION").write_text("1.0.0\n")
  (d / "server.py").write_text("# old server\n")
  (d / "handlers" / "__init__.py").write_text("")
  (d / "handlers" / "a.py").write_text("# old a\n")
  (d / "handlers" / "old_only.py").write_text("# old only\n")
  (d / "device_local.json").write_text("{}")
  return d


class TestApplyCodUpdate:
  @pytest.mark.asyncio
  async def test_success_replaces_shipped_items_and_keeps_local_files(self, cod_dir):
    with _download_returning(_release_tarball(NEW_RELEASE)), \
         patch("handlers.updates.COD_DIR", str(cod_dir)):
      assert await _apply_cod_update({'download_url': 'https://x/y.tar.gz'}) is True

    assert (cod_dir / "VERSION").read_bytes() == b'1.2.0\n'
    assert (cod_dir / "server.py").read_bytes() == b'# new server\n'
    assert (cod_dir / "handlers" / "b.py").read_bytes() == b'# new b\n'
    assert not (cod_dir / "handlers" / "old_only.py").exists()
    assert (cod_dir / "device_local.json").read_text() == "{}"
    leftovers = [p.name for p in cod_dir.iterdir() if p.name.startswith('.')]
    assert leftovers == []

  @pytest.mark.asyncio
  async def test_enospc_partway_leaves_old_install_intact(self, cod_dir):
    before = _snapshot(cod_dir)
    real_copyfile = shutil.copyfile
    calls = {'n': 0}

    def flaky_copyfile(src, dst, *a, **k):
      calls['n'] += 1
      if calls['n'] == 2:
        raise OSError(errno.ENOSPC, "No space left on device")
      return real_copyfile(src, dst, *a, **k)

    with _download_returning(_release_tarball(NEW_RELEASE)), \
         patch("handlers.updates.COD_DIR", str(cod_dir)), \
         patch("shutil.copyfile", side_effect=flaky_copyfile):
      assert await _apply_cod_update({'download_url': 'https://x/y.tar.gz'}) is False

    assert _snapshot(cod_dir) == before

  @pytest.mark.asyncio
  async def test_failed_swap_restores_every_item(self, cod_dir):
    before = _snapshot(cod_dir)
    real_rename = os.rename
    calls = {'n': 0}

    def flaky_rename(src, dst, *a, **k):
      calls['n'] += 1
      if calls['n'] == 4:
        raise OSError(errno.EIO, "I/O error")
      return real_rename(src, dst, *a, **k)

    with _download_returning(_release_tarball(NEW_RELEASE)), \
         patch("handlers.updates.COD_DIR", str(cod_dir)), \
         patch("os.rename", side_effect=flaky_rename):
      assert await _apply_cod_update({'download_url': 'https://x/y.tar.gz'}) is False

    assert _snapshot(cod_dir) == before

  @pytest.mark.asyncio
  async def test_symlink_member_cannot_write_outside(self, cod_dir, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    tb = _release_tarball({'evil/owned.txt': b'pwned', 'VERSION': b'1.2.0\n'},
                          links=[('evil', str(victim))])
    with _download_returning(tb), patch("handlers.updates.COD_DIR", str(cod_dir)):
      await _apply_cod_update({'download_url': 'https://x/y.tar.gz'})
    assert os.listdir(victim) == []

  @pytest.mark.asyncio
  async def test_blocking_work_runs_off_the_event_loop(self, cod_dir):
    loop_thread = threading.get_ident()
    seen = []
    real_open = tarfile.open

    def recording_open(*a, **k):
      seen.append(threading.get_ident())
      return real_open(*a, **k)

    with _download_returning(_release_tarball(NEW_RELEASE)), \
         patch("handlers.updates.COD_DIR", str(cod_dir)), \
         patch("handlers.updates.tarfile.open", side_effect=recording_open):
      assert await _apply_cod_update({'download_url': 'https://x/y.tar.gz'}) is True

    assert seen and all(t != loop_thread for t in seen)

  @pytest.mark.asyncio
  async def test_root_py_files_copied_once(self, cod_dir):
    real_copyfile = shutil.copyfile
    copied = []

    def recording_copyfile(src, dst, *a, **k):
      copied.append(os.path.basename(src))
      return real_copyfile(src, dst, *a, **k)

    with _download_returning(_release_tarball(NEW_RELEASE)), \
         patch("handlers.updates.COD_DIR", str(cod_dir)), \
         patch("shutil.copyfile", side_effect=recording_copyfile):
      assert await _apply_cod_update({'download_url': 'https://x/y.tar.gz'}) is True

    assert copied.count('server.py') == 1


# ─── Item 7: /v1/updates/apply reports failure ──────────────────────

class TestApplyReportsFailure:
  COD = {"available": True, "current": "1.0.0", "latest": "1.2.0",
         "download_url": "https://example.com/x.tar.gz"}
  NO_COD = {"available": False, "current": "1.0.0", "latest": "1.0.0", "summary": ""}
  PLUGINS = {"available": True, "current": "abc", "latest": "def", "summary": ""}
  NO_PLUGINS = {"available": False, "current": "abc", "latest": "abc", "summary": ""}

  @pytest.mark.asyncio
  async def test_cod_failure_is_non_2xx_with_error(self, client):
    c = await client
    with patch("handlers.updates._check_cod_release", return_value=self.COD), \
         patch("handlers.updates._check_plugins", return_value=self.NO_PLUGINS), \
         patch("handlers.updates._apply_cod_update", return_value=False):
      resp = await c.post("/v1/updates/apply")
    data = await resp.json()
    assert resp.status == 500
    assert isinstance(data["error"], str) and data["error"]
    assert data["status"] == "error"
    assert data["cod_updated"] is False
    assert data["plugins_updated"] is False
    assert data["reboot_required"] is False

  @pytest.mark.asyncio
  async def test_plugin_failure_is_non_2xx_with_error(self, client):
    c = await client
    with patch("handlers.updates._check_cod_release", return_value=self.NO_COD), \
         patch("handlers.updates._check_plugins", return_value=self.PLUGINS), \
         patch("handlers.updates._apply_plugin_update",
               return_value={"ok": False, "error": "fatal: boom"}):
      resp = await c.post("/v1/updates/apply")
    data = await resp.json()
    assert resp.status == 500
    assert "boom" in data["error"]
    assert data["plugins_updated"] is False

  @pytest.mark.asyncio
  async def test_partial_failure_keeps_success_flags_and_restart(self, client):
    c = await client
    with patch("handlers.updates._check_cod_release", return_value=self.COD), \
         patch("handlers.updates._check_plugins", return_value=self.PLUGINS), \
         patch("handlers.updates._apply_cod_update", return_value=True), \
         patch("handlers.updates._apply_plugin_update",
               return_value={"ok": False, "error": "install.sh failed"}), \
         patch("handlers.updates._restart_server"):
      resp = await c.post("/v1/updates/apply")
    data = await resp.json()
    assert resp.status == 500
    assert data["cod_updated"] is True
    assert data["plugins_updated"] is False
    assert "install.sh" in data["error"]

  @pytest.mark.asyncio
  async def test_nothing_to_do_is_still_200(self, client):
    c = await client
    with patch("handlers.updates._check_cod_release", return_value=self.NO_COD), \
         patch("handlers.updates._check_plugins", return_value=self.NO_PLUGINS):
      resp = await c.post("/v1/updates/apply")
    data = await resp.json()
    assert resp.status == 200
    assert data["status"] == "ok"
    assert "error" not in data


# ─── Item 13: POST /v1/software/branch validates the branch ─────────

class TestSoftwareBranchValidation:
  @pytest.fixture(autouse=True)
  def _no_pkill(self):
    proc = MagicMock()
    proc.wait = AsyncMock(return_value=0)
    with patch("handlers.software.asyncio.create_subprocess_exec",
               AsyncMock(return_value=proc)):
      yield

  @pytest.mark.asyncio
  async def test_unknown_branch_rejected(self, client, isolate_params):
    c = await client
    (isolate_params / "UpdaterAvailableBranches").write_text("release-v0.11.2,main")
    resp = await c.post("/v1/software/branch", json={"branch": "no-such-branch"})
    assert resp.status == 400
    assert "error" in await resp.json()
    assert not (isolate_params / "UpdaterTargetBranch").exists()

  @pytest.mark.asyncio
  async def test_known_branch_accepted(self, client, isolate_params):
    c = await client
    (isolate_params / "UpdaterAvailableBranches").write_text("release-v0.11.2,main")
    resp = await c.post("/v1/software/branch", json={"branch": "main"})
    assert resp.status == 200
    assert (isolate_params / "UpdaterTargetBranch").read_text() == "main"

  @pytest.mark.asyncio
  async def test_no_branch_list_keeps_old_behaviour(self, client, isolate_params):
    c = await client
    resp = await c.post("/v1/software/branch", json={"branch": "anything"})
    assert resp.status == 200
    assert (isolate_params / "UpdaterTargetBranch").read_text() == "anything"
