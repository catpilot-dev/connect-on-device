"""Self-update installs the new release's Python requirements before the swap.

pip used to run only at boot (setup_service.sh), so a release that bumped or
added a dependency was swapped in, re-exec'd into an ImportError, and the
restart loop spun until a reboot with network. Apply now checks the new
release's requirements.txt and, when something is unmet, installs it the way
setup_service.sh does — aborting with the old install intact if that fails.

No test here runs pip or any other process: `_run_command` is replaced.
"""

import io
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from handlers import updates as updates_module
from handlers.updates import _apply_cod_update

NEW_REQS = b"aiohttp==3.13.5\nnewdep==1.0\n"

PIP_ARGS = ['-m', 'pip', 'install', '--disable-pip-version-check', '--root-user-action=ignore',
            '--no-cache-dir', '--timeout', '10', '--retries', '1', '-r']


@pytest.fixture(autouse=True)
def _clear_cache():
  updates_module._cache["result"] = None
  updates_module._cache["timestamp"] = 0
  yield
  updates_module._cache["result"] = None
  updates_module._cache["timestamp"] = 0


def _tarball(files):
  buf = io.BytesIO()
  with tarfile.open(fileobj=buf, mode='w:gz') as tar:
    for name, data in files.items():
      ti = tarfile.TarInfo(f"connect-on-device/{name}")
      ti.size = len(data)
      tar.addfile(ti, io.BytesIO(data))
  return buf.getvalue()


RELEASE = {'VERSION': b'1.2.0\n', 'server.py': b'# new server\n', 'requirements.txt': NEW_REQS}


def _download_returning(tarball_bytes):
  resp = AsyncMock()
  resp.status = 200
  resp.read = AsyncMock(return_value=tarball_bytes)
  session = AsyncMock()
  session.get = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=resp),
                                                 __aexit__=AsyncMock(return_value=False)))
  ctx = AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=False))
  return patch("aiohttp.ClientSession", return_value=ctx)


def _snapshot(root):
  return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
          for p in sorted(Path(root).rglob('*'))}


@pytest.fixture
def cod_dir(tmp_path):
  d = tmp_path / "cod"
  d.mkdir()
  (d / "VERSION").write_text("1.0.0\n")
  (d / "server.py").write_text("# old server\n")
  (d / "requirements.txt").write_text("aiohttp==3.13.5\n")
  return d


class FakeRunner:
  """Stands in for _run_command; records each call and what the disk looked like."""

  def __init__(self, cod_dir, rootfs='rw,relatime', pip_rc=0, pip_out='', pip_exc=None):
    self.cod_dir = cod_dir
    self.rootfs = rootfs
    self.pip_rc = pip_rc
    self.pip_out = pip_out
    self.pip_exc = pip_exc
    self.calls = []
    self.pip_seen = None
    self.threads = []

  def __call__(self, argv, timeout):
    self.calls.append(list(argv))
    self.threads.append(threading.get_ident())
    if argv[0] == 'findmnt':
      return 0, self.rootfs + '\n'
    if 'pip' in argv:
      self.pip_seen = {
        'requirements': Path(argv[-1]).read_bytes(),
        'installed_version': (self.cod_dir / "VERSION").read_text(),
        'timeout': timeout,
      }
      if self.pip_exc:
        raise self.pip_exc
      return self.pip_rc, self.pip_out
    return 0, ''

  @property
  def pip_calls(self):
    return [c for c in self.calls if 'pip' in c]

  @property
  def mount_calls(self):
    return [c for c in self.calls if 'mount' in c]


def _apply(cod_dir, runner, unmet, release=RELEASE):
  seen = []

  def fake_unmet(path):
    seen.append(Path(path).read_bytes())
    return unmet

  patches = (
    _download_returning(_tarball(release)),
    patch("handlers.updates.COD_DIR", str(cod_dir)),
    patch.object(updates_module, "_run_command", runner),
    patch.object(updates_module, "_unmet_requirements", fake_unmet),
  )
  return patches, seen


async def _run_apply(cod_dir, runner, unmet, release=RELEASE):
  patches, seen = _apply(cod_dir, runner, unmet, release)
  with patches[0], patches[1], patches[2], patches[3]:
    ok = await _apply_cod_update({'download_url': 'https://x/y.tar.gz', 'latest': '1.2.0'})
  return ok, seen


class TestRequirementsDuringApply:
  @pytest.mark.asyncio
  async def test_unmet_requirements_are_installed_before_the_swap(self, cod_dir):
    runner = FakeRunner(cod_dir)
    ok, seen = await _run_apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])

    assert ok is True
    assert seen == [NEW_REQS]                       # checked the NEW release's file
    assert len(runner.pip_calls) == 1
    argv = runner.pip_calls[0]
    assert argv[:3] == ['sudo', '-n', sys.executable]
    assert argv[3:-1] == PIP_ARGS
    assert runner.pip_seen['requirements'] == NEW_REQS
    assert runner.pip_seen['installed_version'] == "1.0.0\n"   # old code still in place
    assert (cod_dir / "VERSION").read_text() == "1.2.0\n"      # swapped afterwards
    assert (cod_dir / "requirements.txt").read_bytes() == NEW_REQS

  @pytest.mark.asyncio
  async def test_nothing_unmet_means_pip_is_not_invoked(self, cod_dir):
    runner = FakeRunner(cod_dir)
    ok, seen = await _run_apply(cod_dir, runner, unmet=[])
    assert ok is True
    assert seen == [NEW_REQS]
    assert runner.calls == []
    assert (cod_dir / "VERSION").read_text() == "1.2.0\n"

  @pytest.mark.asyncio
  async def test_release_without_requirements_file_skips_the_check(self, cod_dir):
    runner = FakeRunner(cod_dir)
    release = {k: v for k, v in RELEASE.items() if k != 'requirements.txt'}
    ok, seen = await _run_apply(cod_dir, runner, unmet=["x (missing)"], release=release)
    assert ok is True
    assert seen == []
    assert runner.calls == []

  @pytest.mark.asyncio
  async def test_pip_failure_aborts_and_keeps_the_old_install(self, cod_dir):
    before = _snapshot(cod_dir)
    runner = FakeRunner(cod_dir, pip_rc=1, pip_out="ERROR: Could not find a version (no network)")
    ok, _ = await _run_apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])
    assert ok is False
    assert _snapshot(cod_dir) == before

  @pytest.mark.asyncio
  async def test_pip_timeout_aborts_and_keeps_the_old_install(self, cod_dir):
    before = _snapshot(cod_dir)
    runner = FakeRunner(cod_dir, pip_exc=subprocess.TimeoutExpired('pip', 300))
    ok, _ = await _run_apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])
    assert ok is False
    assert _snapshot(cod_dir) == before
    assert runner.pip_seen['timeout'] == updates_module.PIP_INSTALL_TIMEOUT

  @pytest.mark.asyncio
  async def test_pip_runs_off_the_event_loop(self, cod_dir):
    runner = FakeRunner(cod_dir)
    loop_thread = threading.get_ident()
    ok, _ = await _run_apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])
    assert ok is True
    assert runner.threads and all(t != loop_thread for t in runner.threads)


class TestReadOnlyRootfs:
  """Like setup_service.sh: remount / rw for pip only if it was ro, then back."""

  @pytest.mark.asyncio
  async def test_readonly_rootfs_is_remounted_around_pip(self, cod_dir):
    runner = FakeRunner(cod_dir, rootfs='ro,relatime')
    ok, _ = await _run_apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])
    assert ok is True
    steps = [('rw' if 'remount,rw' in c else 'ro' if 'remount,ro' in c else 'pip' if 'pip' in c else c[0])
             for c in runner.calls]
    assert steps == ['findmnt', 'rw', 'pip', 'ro']
    assert all(c[:2] == ['sudo', '-n'] for c in runner.mount_calls)

  @pytest.mark.asyncio
  async def test_readonly_rootfs_is_restored_when_pip_fails(self, cod_dir):
    runner = FakeRunner(cod_dir, rootfs='ro,relatime', pip_rc=1)
    ok, _ = await _run_apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])
    assert ok is False
    assert any('remount,ro' in c for c in runner.calls[-1])

  @pytest.mark.asyncio
  async def test_writable_rootfs_is_left_alone(self, cod_dir):
    runner = FakeRunner(cod_dir, rootfs='rw,relatime')
    ok, _ = await _run_apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])
    assert ok is True
    assert runner.mount_calls == []


class TestApplyEndpointReportsRequirementsFailure:
  @pytest.mark.asyncio
  async def test_pip_failure_is_500_in_the_apply_error_shape(self, client, cod_dir):
    c = await client
    before = _snapshot(cod_dir)
    cod = {"available": True, "current": "1.0.0", "latest": "1.2.0",
           "download_url": "https://example.com/x.tar.gz"}
    runner = FakeRunner(cod_dir, pip_rc=1, pip_out="ERROR: No matching distribution found for newdep==1.0")
    patches, _ = _apply(cod_dir, runner, unmet=["newdep==1.0 (missing)"])
    with patches[0], patches[1], patches[2], patches[3], \
         patch("handlers.updates._check_cod_release", return_value=cod), \
         patch("handlers.updates._check_plugins", return_value=None), \
         patch("handlers.updates._restart_server") as restart:
      resp = await c.post("/v1/updates/apply")
      data = await resp.json()

    assert resp.status == 500
    assert data["status"] == "error"
    assert data["cod_updated"] is False
    assert data["plugins_updated"] is False
    assert data["reboot_required"] is False
    assert "requirements" in data["error"]
    assert "newdep" in data["error"]
    assert "1.2.0" in data["error"]
    restart.assert_not_called()
    assert _snapshot(cod_dir) == before


class TestUnmetRequirements:
  def test_uses_the_boot_checker(self, tmp_path, monkeypatch):
    import requirements_check as rc

    def version(name):
      if name.lower() == 'aiohttp':
        return '3.13.3'
      raise rc.PackageNotFoundError(name)
    monkeypatch.setattr(rc, "version", version)
    p = tmp_path / "requirements.txt"
    p.write_bytes(NEW_REQS)
    assert updates_module._unmet_requirements(str(p)) == [
      "aiohttp==3.13.5 (have 3.13.3)", "newdep==1.0 (missing)"]

  def test_checker_failure_counts_as_unmet(self, tmp_path):
    p = tmp_path / "requirements.txt"
    p.write_text("not a valid requirement ===\n")
    unmet = updates_module._unmet_requirements(str(p))
    assert len(unmet) == 1 and unmet[0].startswith("requirements check failed")


class TestRunCommand:
  def test_timeout_terminates_then_raises(self):
    proc = MagicMock()
    proc.communicate = MagicMock(side_effect=[subprocess.TimeoutExpired('x', 1), (b'partial', None)])
    with patch("handlers.updates.subprocess.Popen", return_value=proc) as popen:
      with pytest.raises(subprocess.TimeoutExpired):
        updates_module._run_command(['sudo', '-n', 'true'], 1)
    popen.assert_called_once()
    proc.terminate.assert_called_once()
    proc.kill.assert_not_called()

  def test_returns_code_and_output(self):
    proc = MagicMock()
    proc.communicate = MagicMock(return_value=(b'ok\n', None))
    proc.returncode = 3
    with patch("handlers.updates.subprocess.Popen", return_value=proc):
      assert updates_module._run_command(['x'], 5) == (3, 'ok\n')
