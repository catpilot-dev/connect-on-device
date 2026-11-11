"""Regression tests for handlers/plugins.py defects."""

import json
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _git(*args, cwd=None):
  return subprocess.run(
    ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main",
     "-c", "protocol.file.allow=always", *args],
    cwd=cwd, check=True, capture_output=True, text=True,
  ).stdout.strip()


def _commit(work, msg):
  (work / "marker.txt").write_text(msg)
  _git("add", "-A", cwd=work)
  _git("commit", "-q", "-m", msg, cwd=work)
  return _git("rev-parse", "HEAD", cwd=work)


def _make_remote(root, name, branches):
  """Bare repo with {branch: commit message}; HEAD on main. Returns (url, {branch: sha})."""
  bare = root / f"{name}.git"
  work = root / f"{name}-work"
  _git("init", "-q", "--bare", str(bare))
  _git("init", "-q", str(work))
  (work / "install.sh").write_text("#!/bin/bash\nexit 0\n")
  shas = {}
  shas["main"] = _commit(work, f"{name} main")
  _git("branch", "-M", "main", cwd=work)
  for br, msg in branches.items():
    if br == "main":
      continue
    _git("checkout", "-q", "-b", br, "main", cwd=work)
    shas[br] = _commit(work, msg)
  _git("push", "-q", f"file://{bare}", "--all", cwd=work)
  _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
  return f"file://{bare}", shas, work


@pytest.fixture
def env(tmp_path, isolate_params):
  """Fake catpilot repo on release-v0.11.2 plus a plugins remote."""
  catpilot = tmp_path / "openpilot"
  _git("init", "-q", "-b", "release-v0.11.2", str(catpilot))
  (catpilot / "x").write_text("x")
  _git("add", "-A", cwd=catpilot)
  _git("commit", "-q", "-m", "c", cwd=catpilot)

  url, shas, work = _make_remote(tmp_path, "plugins", {"release-v0.11.2": "plugins release"})
  (isolate_params / "PluginRepoUrl").write_text(url)
  repo = tmp_path / "plugins-repo"
  with patch("handlers.plugins.PLUGINS_REPO_DIR", str(repo)), \
       patch("handlers.plugins.OPENPILOT_DIR", str(catpilot)), \
       patch("handlers.plugins.BUILD_HASH_FILE", str(tmp_path / "build_hash")), \
       patch("handlers.updates.PLUGIN_REPO_DIR", str(repo)), \
       patch("handlers.updates.OPENPILOT_DIR", str(catpilot)):
    yield {"root": tmp_path, "url": url, "shas": shas, "work": work, "repo": repo,
           "params": isolate_params}


def _head(repo):
  return _git("rev-parse", "HEAD", cwd=repo)


# ─── Item 1: install/update follows catpilot's branch ───────────────

class TestRepoInstallBranch:
  @pytest.mark.asyncio
  async def test_single_branch_clone_updates_on_catpilot_branch(self, client, env):
    c = await client
    _git("clone", "-q", "--depth=1", "-b", "release-v0.11.2", env["url"], str(env["repo"]))
    _git("checkout", "-q", "release-v0.11.2", cwd=env["work"])
    new_sha = _commit(env["work"], "plugins release 2")
    _git("push", "-q", env["url"], "release-v0.11.2", cwd=env["work"])

    resp = await c.post("/v1/plugins/repo/install")
    body = await resp.json()
    assert resp.status == 200, body
    assert _head(env["repo"]) == new_sha

  @pytest.mark.asyncio
  async def test_full_clone_is_not_moved_to_main(self, client, env):
    c = await client
    _git("clone", "-q", "-b", "release-v0.11.2", env["url"], str(env["repo"]))

    resp = await c.post("/v1/plugins/repo/install")
    assert resp.status == 200, await resp.json()
    assert _head(env["repo"]) == env["shas"]["release-v0.11.2"]

  @pytest.mark.asyncio
  async def test_fresh_clone_uses_catpilot_branch(self, client, env):
    c = await client
    resp = await c.post("/v1/plugins/repo/install")
    assert resp.status == 200, await resp.json()
    assert _head(env["repo"]) == env["shas"]["release-v0.11.2"]

  @pytest.mark.asyncio
  async def test_changed_repo_url_is_applied(self, client, env):
    c = await client
    _git("clone", "-q", "-b", "release-v0.11.2", env["url"], str(env["repo"]))
    fork_url, fork_shas, _ = _make_remote(env["root"], "fork", {"release-v0.11.2": "fork release"})
    (env["params"] / "PluginRepoUrl").write_text(fork_url)

    resp = await c.post("/v1/plugins/repo/install")
    assert resp.status == 200, await resp.json()
    assert _git("remote", "get-url", "origin", cwd=env["repo"]) == fork_url
    assert _head(env["repo"]) == fork_shas["release-v0.11.2"]


# ─── Items 11 + 12: toggle / list ───────────────────────────────────

@pytest.fixture
def runtime(tmp_path):
  rt = tmp_path / "plugins-runtime"
  for pid in ("speedlimitd", "mapd"):
    (rt / pid).mkdir(parents=True)
    (rt / pid / "plugin.json").write_text(json.dumps({"name": pid}))
  (rt / "mapd" / ".enforced").write_text("")
  with patch("handlers.plugins.PLUGINS_RUNTIME_DIR", str(rt)), \
       patch("handlers.plugins.BUILD_HASH_FILE", str(tmp_path / "build_hash")):
    yield rt


class TestPlugindCallsOffLoop:
  @pytest.mark.asyncio
  async def test_list_and_toggle_do_not_block_the_loop(self, client, runtime):
    c = await client
    loop_thread = threading.get_ident()
    seen = []

    def fake_urlopen(*a, **k):
      seen.append(threading.get_ident())
      raise urllib.error.URLError("refused")

    with patch("handlers.plugins.urllib.request.urlopen", side_effect=fake_urlopen):
      r1 = await c.get("/v1/plugins")
      r2 = await c.post("/v1/plugins/speedlimitd/toggle")

    assert r1.status == 200 and r2.status == 200
    assert len(seen) == 2
    assert all(t != loop_thread for t in seen)


class TestToggleFallbackIdempotent:
  @pytest.mark.asyncio
  async def test_enable_when_plugind_already_removed_marker(self, client, runtime):
    c = await client
    marker = runtime / "speedlimitd" / ".disabled"
    marker.write_text("")

    def plugind_acted_then_timed_out(path):
      marker.unlink()
      return None

    with patch("handlers.plugins._plugind_put", side_effect=plugind_acted_then_timed_out):
      resp = await c.post("/v1/plugins/speedlimitd/toggle")

    assert resp.status == 200
    assert (await resp.json())["enabled"] is True
    assert not marker.exists()

  @pytest.mark.asyncio
  async def test_disable_when_plugind_already_created_marker(self, client, runtime):
    c = await client
    marker = runtime / "speedlimitd" / ".disabled"

    def plugind_acted_then_timed_out(path):
      marker.write_text("")
      return None

    with patch("handlers.plugins._plugind_put", side_effect=plugind_acted_then_timed_out):
      resp = await c.post("/v1/plugins/speedlimitd/toggle")

    assert resp.status == 200
    assert (await resp.json())["enabled"] is False
    assert marker.exists()


class TestEnforcedPluginToggle:
  @pytest.mark.asyncio
  async def test_enforced_plugin_toggle_is_refused(self, client, runtime):
    c = await client
    calls = []
    with patch("handlers.plugins._plugind_put", side_effect=lambda p: calls.append(p)):
      resp = await c.post("/v1/plugins/mapd/toggle")

    assert resp.status == 409
    assert "error" in await resp.json()
    assert not (runtime / "mapd" / ".disabled").exists()
    assert calls == []

  @pytest.mark.asyncio
  async def test_list_still_reports_it_locked(self, client, runtime):
    c = await client
    with patch("handlers.plugins._plugind_get", return_value=None):
      resp = await c.get("/v1/plugins")
    mapd = next(p for p in await resp.json() if p["id"] == "mapd")
    assert mapd["locked"] is True and mapd["enabled"] is True


class TestSortOrder:
  def test_lane_keeping_has_its_slot(self):
    from handlers.plugins import _SORT_ORDER
    assert "lane_keeping" in _SORT_ORDER
    assert "lane_centering" not in _SORT_ORDER
