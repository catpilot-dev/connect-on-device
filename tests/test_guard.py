"""The test sandbox itself: see guard.py."""

import asyncio
import io
import os
import socket
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from handlers import updates as updates_module
from tests import guard

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def refused():
  """The violations this test provokes on purpose, taken off the record."""
  seen = len(guard.violations)

  def take():
    tried = guard.violations[seen:]
    del guard.violations[seen:]
    return tried
  yield take
  take()


class TestNetwork:
  def test_remote_connect_is_refused(self, refused):
    with socket.socket() as s:
      with pytest.raises(guard.Blocked):
        s.connect(("192.0.2.1", 443))   # TEST-NET-1: never answers anyway
    assert refused() == ["network socket.connect 192.0.2.1:443"]

  def test_name_lookup_is_refused(self, refused):
    with pytest.raises(guard.Blocked):
      socket.getaddrinfo("api.github.com", 443)
    assert refused() == ["network name lookup api.github.com"]

  def test_loopback_works(self):
    with socket.socket() as server, socket.socket() as client:
      server.bind(("127.0.0.1", 0))
      server.listen()
      client.connect(server.getsockname())

  @pytest.mark.asyncio
  async def test_update_check_cannot_reach_github(self, refused):
    """The real code, unmocked: COD swallows the error, the record remains."""
    result = await updates_module._check_cod_release()
    assert result["available"] is False
    assert any("api.github.com" in t for t in refused())


class TestFiles:
  @pytest.mark.parametrize("path", [
    REPO / "guard-probe",                        # the checkout
    REPO / "handlers" / "guard-probe",
    Path.home() / "guard-probe",                 # anywhere outside the temp dir
  ])
  def test_write_outside_tmp_is_refused(self, path, refused):
    with pytest.raises(guard.Blocked):
      path.write_text("x")
    assert not path.exists()
    assert refused()

  def test_rename_into_the_checkout_is_refused(self, tmp_path, refused):
    src = tmp_path / "VERSION"
    src.write_text("9.9.9\n")
    with pytest.raises(guard.Blocked):
      os.rename(src, REPO / "VERSION")
    assert refused()
    assert src.exists()

  def test_removal_through_a_dir_fd_is_refused(self, refused):
    fd = os.open(REPO, os.O_RDONLY)
    try:
      with pytest.raises(guard.Blocked):
        os.unlink("VERSION", dir_fd=fd)
    finally:
      os.close(fd)
    assert (REPO / "VERSION").exists()
    assert refused()

  def test_tmp_is_writable(self, tmp_path):
    (tmp_path / "f").write_text("x")
    os.remove(tmp_path / "f")

  def test_checkout_under_the_temp_dir_stays_protected(self, monkeypatch, tmp_path):
    monkeypatch.setattr(guard, "REPO", str(tmp_path / "checkout"))
    assert not guard.may_write(tmp_path / "checkout" / "VERSION")
    assert guard.may_write(tmp_path / "other")

  def test_install_dirs_are_in_tmp(self, isolate_install_dirs):
    for d in (updates_module.COD_DIR, updates_module.PLUGIN_REPO_DIR, updates_module.OPENPILOT_DIR):
      assert d.startswith(str(isolate_install_dirs))
    assert updates_module.VERSION_FILE.startswith(str(isolate_install_dirs))


@pytest.mark.asyncio
async def test_an_update_cannot_be_unpacked_over_the_checkout(refused):
  """What the sandbox is for, with every other protection taken away."""
  buf = io.BytesIO()
  with tarfile.open(fileobj=buf, mode='w:gz') as tar:
    info = tarfile.TarInfo("connect-on-device/VERSION")
    info.size = 6
    tar.addfile(info, io.BytesIO(b"9.9.9\n"))
  resp = AsyncMock()
  resp.status = 200
  resp.read = AsyncMock(return_value=buf.getvalue())
  session = AsyncMock()
  session.get = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=resp),
                                                 __aexit__=AsyncMock(return_value=False)))
  ctx = AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=False))
  version_before = (REPO / "VERSION").read_text()

  with patch("aiohttp.ClientSession", return_value=ctx), patch("handlers.updates.COD_DIR", str(REPO)):
    assert await updates_module._apply_cod_update({'download_url': 'https://x/y.tar.gz'}) is False

  assert (REPO / "VERSION").read_text() == version_before
  assert not list(REPO.glob(".*.cod-*"))
  assert any(str(REPO) in t for t in refused())


class TestProcesses:
  @pytest.mark.parametrize("argv", [
    ["curl", "https://example.com"],
    ["sudo", "-n", "true"],
    ["/usr/bin/python3", "-m", "pip", "install", "x"],
  ])
  def test_program_is_not_spawned(self, argv, refused):
    with pytest.raises(guard.Blocked):
      subprocess.run(argv)
    assert refused()

  @pytest.mark.asyncio
  async def test_asyncio_spawn_is_refused_too(self, refused):
    with pytest.raises(guard.Blocked):
      await asyncio.create_subprocess_exec("wget", "https://example.com")
    assert refused() == ["process wget"]

  def test_git_in_a_child_has_no_network_transport(self, tmp_path):
    out = subprocess.run(["git", "ls-remote", "https://github.com/catpilot-dev/plugins.git"],
                         capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode != 0
    assert "transport 'https' not allowed" in out.stderr
