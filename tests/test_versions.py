"""Two-part (1.0) and three-part (1.0.1, 0.11.2) release names.

The channel is the whole version before the date: 1.0 and 1.0.1 are different
catpilot releases, so a device on one is never offered the other.
"""

import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from handlers.updates import _check_cod_release, _pick_channel_release, _version_key

REPO = Path(__file__).resolve().parent.parent


def _rel(tag):
  return {'tag_name': tag, 'body': '', 'assets': [
    {'name': f'cod-{tag}.tar.gz', 'browser_download_url': f'https://example.com/cod-{tag}.tar.gz'}]}


PUBLISHED = [_rel(t) for t in (
  'v1.0.1-2027.03.01', 'v1.0.1', 'v1.0-2027.01.15', 'v1.0',
  'v0.11.2-2026.12.13', 'v0.11.2',
)]


class TestParsing:
  @pytest.mark.parametrize("version", ["1.0", "1.0.1", "0.11.2", "1.0-2027.01.15", "1.0.1-2027.01.15"])
  def test_release_names_parse(self, version):
    assert _version_key(version) is not None

  @pytest.mark.parametrize("version", ["1", "1.0.0.1", "1.0-dev", "1.0-2027.1.15", "1.", "release-v1.0"])
  def test_other_strings_do_not(self, version):
    assert _version_key(version) is None

  def test_rolling_sorts_above_its_bootstrap(self):
    assert _version_key("1.0") < _version_key("1.0-2027.01.15") < _version_key("1.0-2027.02.01")


class TestChannels:
  @pytest.mark.parametrize("channel,expected", [
    ("1.0", "v1.0-2027.01.15"),
    ("1.0.1", "v1.0.1-2027.03.01"),
    ("0.11.2", "v0.11.2-2026.12.13"),
  ])
  def test_each_channel_gets_its_own_newest(self, channel, expected):
    assert _pick_channel_release(PUBLISHED, channel)['tag_name'] == expected

  def test_neighbouring_channels_are_never_offered(self):
    assert _pick_channel_release([_rel('v1.0.1'), _rel('v1.0.1-2027.03.01')], '1.0') is None
    assert _pick_channel_release([_rel('v1.0'), _rel('v1.0-2027.03.01')], '1.0.1') is None
    assert _pick_channel_release([_rel('v1.0.0')], '1.0') is None


async def _check(local, releases):
  resp = AsyncMock()
  resp.status = 200
  resp.json = AsyncMock(return_value=releases)
  session = AsyncMock()
  session.get = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=resp),
                                                 __aexit__=AsyncMock(return_value=False)))
  ctx = AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=False))
  with patch("handlers.updates._read_local_version", return_value=local), \
       patch("aiohttp.ClientSession", return_value=ctx):
    return await _check_cod_release()


class TestCheck:
  @pytest.mark.asyncio
  async def test_1_0_device_is_offered_its_rolling_release(self):
    result = await _check("1.0", PUBLISHED)
    assert (result['available'], result['latest']) == (True, "1.0-2027.01.15")

  @pytest.mark.asyncio
  async def test_1_0_device_ignores_1_0_1(self):
    result = await _check("1.0", [_rel('v1.0.1'), _rel('v1.0')])
    assert (result['available'], result['latest']) == (False, "1.0")

  @pytest.mark.asyncio
  async def test_1_0_1_device_ignores_1_0(self):
    result = await _check("1.0.1", [_rel('v1.0-2027.04.01'), _rel('v1.0.1')])
    assert (result['available'], result['latest']) == (False, "1.0.1")


# ─── make_release.sh, on a throwaway repo with a stand-in npm ───────

@pytest.fixture
def release_repo(tmp_path):
  repo = tmp_path / "repo"
  (repo / "handlers").mkdir(parents=True)
  (repo / "frontend").mkdir()
  shutil.copy(REPO / "make_release.sh", repo / "make_release.sh")
  for name in ("server.py", "handlers/__init__.py", "setup_service.sh", "requirements.txt",
               "README.md", "frontend/package.json"):
    (repo / name).write_text("# stand-in\n")
  (repo / "handlers" / "__init__.py").write_text("")
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir()
  npm = bin_dir / "npm"
  npm.write_text("#!/bin/sh\nmkdir -p ../static && echo '<html></html>' > ../static/index.html\n")
  npm.chmod(0o755)

  def build(version, *args):
    (repo / "VERSION").write_text(version + "\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    if not (repo / ".git").exists():
      subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A", "--", ".", ":!dist", ":!static"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(tmp_path)}
    return subprocess.run(["bash", str(repo / "make_release.sh"), *args],
                          env=env, capture_output=True, text=True)

  build.repo = repo
  return build


def _built(repo):
  [asset] = (repo / "dist").glob("*.tar.gz")
  with tarfile.open(asset) as tar:
    return asset.name, tar.extractfile("connect-on-device/VERSION").read().decode().strip()


class TestMakeRelease:
  @pytest.mark.parametrize("version", ["1.0", "1.0.1", "0.11.2"])
  def test_bootstrap(self, release_repo, version):
    out = release_repo(version)
    assert out.returncode == 0, out.stderr
    assert _built(release_repo.repo) == (f"cod-v{version}.tar.gz", version)

  def test_bootstrap_from_a_rolling_version_file(self, release_repo):
    out = release_repo("1.0-2027.01.15")
    assert out.returncode == 0, out.stderr
    assert _built(release_repo.repo) == ("cod-v1.0.tar.gz", "1.0")

  def test_rolling(self, release_repo):
    out = release_repo("1.0", "--rolling")
    assert out.returncode == 0, out.stderr
    name, version = _built(release_repo.repo)
    assert re.fullmatch(r"1\.0-\d{4}\.\d{2}\.\d{2}", version)
    assert name == f"cod-v{version}.tar.gz"
    assert f"git tag v{version} " in out.stdout

  @pytest.mark.parametrize("version", ["1", "1.0.0.1", "v1.0", "1.x", ""])
  def test_malformed_version_is_refused(self, release_repo, version):
    out = release_repo(version)
    assert out.returncode != 0
    assert "VERSION" in out.stderr
    assert not (release_repo.repo / "dist").exists()
