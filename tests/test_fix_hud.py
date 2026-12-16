"""Regression tests for the offline HUD video render (handlers/hud.py,
handlers/hud_data.py, render_clip_headless.py).

The real renderer needs device hardware, so handler tests spawn a stand-in
(FAKE_RENDER below) that writes the status file and output the way
render_clip_headless.py does: progress into --status-file, the video into the
partial path next to --output, renamed to --output only when finished.
"""

import asyncio
import importlib.util
import json
import os
import sys
import threading
import types
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from handlers import hud as hud_mod  # noqa: E402
from handlers import hud_data  # noqa: E402
import render_clip_headless  # noqa: E402

LID = "00000042--abc123"
OTHER_LID = "00000100--def456"

FAKE_RENDER = r'''
import json, os, sys, time
from pathlib import Path

argv = sys.argv[1:]
def arg(name):
    return argv[argv.index(name) + 1] if name in argv else None

out, status = arg("--output"), arg("--status-file")
mode = os.environ.get("FAKE_HUD_MODE", "ok")
spawnlog = os.environ.get("FAKE_HUD_SPAWNLOG")
if spawnlog:
    with open(spawnlog, "a") as f:
        f.write(json.dumps(argv) + "\n")
partial = str(Path(out).with_suffix(".partial.mp4"))

def write_status(d):
    with open(status + ".tmp", "w") as f:
        json.dump(d, f)
    os.replace(status + ".tmp", status)

time.sleep(float(os.environ.get("FAKE_HUD_DELAY", "0")))
write_status({"status": "rendering", "elapsed_sec": 0, "total_sec": 1, "phase": "recording"})
with open(partial, "wb") as f:
    f.write(f"{arg('--start')}-{arg('--end')}|".encode() + b"\0" * 4096)
    f.flush()
    if mode == "flood":
        # tqdm progress bar + ffmpeg warnings over a long render
        for _ in range(400):
            sys.stderr.write("x" * 1023 + "\n")
        sys.stderr.flush()
    elif mode == "hang":
        time.sleep(60)
    elif mode == "die":
        sys.stderr.write("No messages to render\n")
        sys.stderr.flush()
        os._exit(1)
os.replace(partial, out)
write_status({"status": "complete", "output": out, "elapsed_sec": 1, "total_sec": 1})
'''


@pytest_asyncio.fixture
async def hud(monkeypatch, tmp_path):
    cache = tmp_path / "hud_cache"
    script = tmp_path / "fake_render.py"
    script.write_text(FAKE_RENDER)
    monkeypatch.setattr(hud_mod, "HUD_CACHE_DIR", cache)
    monkeypatch.setattr(hud_mod, "_get_render_script", lambda: script)
    monkeypatch.setattr(hud_mod, "PYTHON_BIN", sys.executable)
    monkeypatch.setattr(hud_mod, "RENDER_POLL_SEC", 0.05, raising=False)
    monkeypatch.setenv("FAKE_HUD_SPAWNLOG", str(tmp_path / "spawns.jsonl"))
    monkeypatch.setenv("FAKE_HUD_MODE", "ok")
    hud_mod._hud_prerender_tasks.clear()
    yield SimpleNamespace(cache=cache, spawns=tmp_path / "spawns.jsonl")
    for task in list(hud_mod._hud_prerender_tasks.values()):
        proc = task.get("proc")
        if proc and proc.returncode is None:
            proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                pass
        watcher = task.get("watcher")
        if watcher:
            watcher.cancel()
    hud_mod._hud_prerender_tasks.clear()


def _spawns(h) -> list[list[str]]:
    if not h.spawns.exists():
        return []
    return [json.loads(line) for line in h.spawns.read_text().splitlines()]


async def _prerender(c, lid, start, end, **extra):
    return await c.post(f"/v1/route/{lid}/hud/prerender", json={"start": start, "end": end, **extra})


async def _progress(c, lid):
    resp = await c.get(f"/v1/route/{lid}/hud/progress")
    assert resp.status == 200
    return await resp.json()


async def _wait_progress(c, lid, want, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        p = await _progress(c, lid)
        if p["status"] in want or loop.time() > deadline:
            return p
        await asyncio.sleep(0.05)


async def _wait_file(path: Path, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.exists() and loop.time() < deadline:
        await asyncio.sleep(0.05)


async def _settled(fullname):
    """Wait for the render's process and its watcher to finish."""
    task = hud_mod._hud_prerender_tasks.get(fullname)
    if task and task.get("proc"):
        await asyncio.wait_for(task["proc"].wait(), 10)
    if task and task.get("watcher"):
        await asyncio.wait_for(task["watcher"], 10)


def _fullname(c, lid):
    return c.server.app["store"].get_route(lid)["fullname"]


def _partial_of(output: Path) -> Path:
    return output.with_suffix(".partial.mp4")


def _cache_files(h, suffix):
    return sorted(p for p in h.cache.glob(f"*{suffix}")) if h.cache.exists() else []


# ─── 1. stderr is never an unread pipe ───────────────────────────────

@pytest.mark.asyncio
async def test_render_with_lots_of_stderr_finishes(client, hud, monkeypatch):
    """~400 KB of progress-bar output must not block the render on a full pipe."""
    monkeypatch.setenv("FAKE_HUD_MODE", "flood")
    c = await client
    assert (await _prerender(c, LID, 0, 60)).status == 200
    p = await _wait_progress(c, LID, {"complete", "error"}, timeout=10)
    assert p["status"] == "complete", p


# ─── 2. a partial MP4 is never "complete" ────────────────────────────

@pytest.mark.asyncio
async def test_second_start_during_render_is_not_complete(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    c = await client
    await _prerender(c, LID, 0, 60)
    task = hud_mod._hud_prerender_tasks[_fullname(c, LID)]
    await _wait_file(Path(task["status_file"]))
    data = await (await _prerender(c, LID, 0, 60)).json()
    assert data["status"] == "rendering"


@pytest.mark.asyncio
async def test_dead_render_leaves_no_output(client, hud, monkeypatch):
    """A render that dies mid-way must not leave a file a later Start reports as complete."""
    monkeypatch.setenv("FAKE_HUD_MODE", "die")
    c = await client
    await _prerender(c, LID, 0, 60)
    output = Path(hud_mod._hud_prerender_tasks[_fullname(c, LID)]["output"])
    await _settled(_fullname(c, LID))
    assert not _partial_of(output).exists()
    assert not output.exists()
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    data = await (await _prerender(c, LID, 0, 60)).json()
    assert data["status"] == "rendering"


@pytest.mark.asyncio
async def test_replaced_render_removes_its_partial(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    c = await client
    await _prerender(c, LID, 0, 60)
    old = dict(hud_mod._hud_prerender_tasks[_fullname(c, LID)])
    await _wait_file(_partial_of(Path(old["output"])))
    assert _partial_of(Path(old["output"])).exists()
    await _prerender(c, LID, 60, 120)
    await asyncio.wait_for(old["proc"].wait(), 10)
    await asyncio.sleep(0.2)
    assert not _partial_of(Path(old["output"])).exists()
    assert not Path(old["output"]).exists()


# ─── 3. /hud/video serves exactly the requested range ────────────────

@pytest.mark.asyncio
async def test_video_serves_requested_range_even_after_restart(client, hud):
    c = await client
    await _prerender(c, LID, 0, 60)
    assert (await _wait_progress(c, LID, {"complete", "error"}))["status"] == "complete"
    await _settled(_fullname(c, LID))
    await _prerender(c, LID, 60, 120)
    assert (await _wait_progress(c, LID, {"complete", "error"}))["status"] == "complete"
    await _settled(_fullname(c, LID))

    # range A is cached; requesting it must not disturb which file each URL gets
    assert (await (await _prerender(c, LID, 0, 60)).json())["status"] == "complete"
    resp = await c.get(f"/v1/route/{LID}/hud/video?start=0&end=60")
    assert resp.status == 200
    assert (await resp.read()).startswith(b"0-60|")
    assert "86400" not in resp.headers.get("Cache-Control", "")

    hud_mod._hud_prerender_tasks.clear()   # COD restart
    resp = await c.get(f"/v1/route/{LID}/hud/video?start=60&end=120")
    assert resp.status == 200
    assert (await resp.read()).startswith(b"60-120|")
    # the same numbers prerender rounds find the same file
    resp = await c.get(f"/v1/route/{LID}/hud/video?start=0.2&end=59.8")
    assert resp.status == 200
    assert (await resp.read()).startswith(b"0-60|")


@pytest.mark.asyncio
async def test_video_for_unrendered_range_is_json_404(client, hud):
    c = await client
    resp = await c.get(f"/v1/route/{LID}/hud/video?start=5&end=50")
    assert resp.status == 404
    assert "error" in await resp.json(content_type=None)


@pytest.mark.asyncio
async def test_video_without_range_is_rejected(client, hud):
    c = await client
    resp = await c.get(f"/v1/route/{LID}/hud/video")
    assert resp.status in (400, 404)
    assert "error" in await resp.json(content_type=None)


# ─── 4. cancel keeps finished renders ───────────────────────────────

@pytest.mark.asyncio
async def test_cancel_after_completion_keeps_the_render(client, hud):
    c = await client
    await _prerender(c, LID, 0, 60)
    assert (await _wait_progress(c, LID, {"complete", "error"}))["status"] == "complete"
    output = Path(hud_mod._hud_prerender_tasks[_fullname(c, LID)]["output"])
    await _settled(_fullname(c, LID))
    resp = await c.post(f"/v1/route/{LID}/hud/cancel")
    assert (await resp.json())["status"] == "idle"
    assert output.is_file()
    assert (await (await _prerender(c, LID, 0, 60)).json())["status"] == "complete"
    assert len(_spawns(hud)) == 1


@pytest.mark.asyncio
async def test_cancel_running_render_removes_partial(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    c = await client
    await _prerender(c, LID, 0, 60)
    task = hud_mod._hud_prerender_tasks[_fullname(c, LID)]
    output = Path(task["output"])
    await _wait_file(_partial_of(output))
    resp = await c.post(f"/v1/route/{LID}/hud/cancel")
    assert (await resp.json())["status"] == "cancelled"
    assert task["proc"].returncode is not None
    assert not _partial_of(output).exists()
    assert not output.exists()
    assert (await _progress(c, LID))["status"] == "idle"


@pytest.mark.asyncio
async def test_cancel_with_nothing_running_is_idle(client, hud):
    c = await client
    resp = await c.post(f"/v1/route/{LID}/hud/cancel")
    assert (await resp.json())["status"] == "idle"


# ─── 5. progress never stays "rendering" for a dead process ─────────

@pytest.mark.asyncio
async def test_progress_reports_error_when_process_dies(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "die")
    c = await client
    await _prerender(c, LID, 0, 60)
    p = await _wait_progress(c, LID, {"complete", "error"}, timeout=5)
    assert p["status"] == "error", p
    assert "No messages to render" in p.get("error", "")


@pytest.mark.asyncio
async def test_stale_status_file_is_not_reported(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    monkeypatch.setenv("FAKE_HUD_DELAY", "2")
    c = await client
    hud.cache.mkdir(parents=True, exist_ok=True)
    (hud.cache / f"{LID}_0_60.status.json").write_text(json.dumps({"status": "complete"}))
    await _prerender(c, LID, 0, 60)
    assert (await _progress(c, LID))["status"] == "rendering"


# ─── 6. concurrent starts spawn one render ───────────────────────────

@pytest.mark.asyncio
async def test_concurrent_prerenders_spawn_one_render(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    real = asyncio.create_subprocess_exec

    async def slow_spawn(*a, **kw):
        await asyncio.sleep(0.2)
        return await real(*a, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow_spawn)
    c = await client
    r1, r2 = await asyncio.gather(_prerender(c, LID, 0, 60), _prerender(c, LID, 0, 60))
    assert r1.status == r2.status == 200
    await _wait_file(hud.spawns)
    await asyncio.sleep(1.0)
    assert len(_spawns(hud)) == 1


# ─── 7. going onroad stops a render ──────────────────────────────────

@pytest.mark.asyncio
async def test_onroad_stops_running_render(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    c = await client
    await _prerender(c, LID, 0, 60)
    task = hud_mod._hud_prerender_tasks[_fullname(c, LID)]
    output = Path(task["output"])
    await _wait_file(_partial_of(output))
    monkeypatch.setattr(hud_mod, "is_onroad", lambda: True, raising=False)
    await asyncio.wait_for(task["proc"].wait(), 15)
    p = await _wait_progress(c, LID, {"error"}, timeout=2)
    assert p["status"] == "error"
    assert "onroad" in p["error"].lower()
    await asyncio.sleep(0.2)
    assert not _partial_of(output).exists()


# ─── 8. one HUD render at a time ─────────────────────────────────────

@pytest.mark.asyncio
async def test_render_for_second_route_is_refused(client, hud, monkeypatch):
    """Both renders would share hud_cache/preview.jpg (and the C3's GPU/encoder)."""
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    c = await client
    assert (await _prerender(c, LID, 0, 60)).status == 200
    resp = await _prerender(c, OTHER_LID, 0, 60)
    assert resp.status == 409
    assert "error" in await resp.json(content_type=None)
    await _wait_file(hud.spawns)
    await asyncio.sleep(0.3)
    assert len(_spawns(hud)) == 1


# ─── 10. cache key ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_old_cache_tag_is_not_served(client, hud, monkeypatch):
    monkeypatch.setenv("FAKE_HUD_MODE", "hang")
    c = await client
    hud.cache.mkdir(parents=True, exist_ok=True)
    safe = _fullname(c, LID).replace("/", "_")
    (hud.cache / f"{safe}_0_60_drm_f20.mp4").write_bytes(b"\0" * 5000)  # black-camera era
    data = await (await _prerender(c, LID, 0, 60)).json()
    assert data["status"] == "rendering"


@pytest.mark.asyncio
async def test_quality_does_not_split_the_cache(client, hud):
    """The renderer ignores fps, so "low" produces the same video as the default."""
    c = await client
    await _prerender(c, LID, 0, 60, quality="low")
    assert (await _wait_progress(c, LID, {"complete", "error"}))["status"] == "complete"
    await _settled(_fullname(c, LID))
    assert (await (await _prerender(c, LID, 0, 60)).json())["status"] == "complete"
    assert len(_spawns(hud)) == 1


# ─── 14. the render argv carries only what the script uses ──────────

@pytest.mark.asyncio
async def test_render_argv_is_accepted_and_minimal(client, hud):
    c = await client
    await _prerender(c, LID, 0, 60)
    await _wait_progress(c, LID, {"complete", "error"})
    (argv,) = _spawns(hud)
    for dead in ("--fps", "--scale", "--route-date", "--op-version", "--op-branch",
                 "--op-commit", "--car-fingerprint"):
        assert dead not in argv
    args = render_clip_headless._parse_args(argv)
    assert (args.start, args.end) == (0, 60)


def test_screenshot_worker_argv_still_parses():
    argv = ["--route-name", "d|2026-01-01--00-00-00", "--local-id", LID, "--dongle-id", "d",
            "--data-dir", "/data/media/0/realdata", "--screenshot-at", "12.30",
            "--output", "/tmp/x.png", "--status-file", "/tmp/x.status.json"]
    args = render_clip_headless._parse_args(argv)
    assert args.screenshot_at == 12.3


def test_removed_render_args_are_rejected():
    base = ["--local-id", LID, "--dongle-id", "d", "--data-dir", "/x",
            "--output", "/tmp/x.mp4", "--status-file", "/tmp/x.json"]
    with pytest.raises(SystemExit):
        render_clip_headless._parse_args(base + ["--fps", "20"])


# ─── 2 + 5, script side: partial output and terminal status ─────────

def _stub_render_env(monkeypatch, tmp_path, clip_impl):
    """Run render_clip_headless.main() with openpilot replaced by stubs."""
    def pkg(name):
        m = types.ModuleType(name)
        m.__path__ = []
        monkeypatch.setitem(sys.modules, name, m)
        return m

    for name in ("openpilot", "openpilot.common", "openpilot.tools", "openpilot.tools.lib",
                 "openpilot.tools.clip"):
        pkg(name)
    route_mod = types.ModuleType("openpilot.tools.lib.route")
    route_mod.Route = lambda name, data_dir=None: SimpleNamespace(name=name)
    monkeypatch.setitem(sys.modules, "openpilot.tools.lib.route", route_mod)
    run_mod = types.ModuleType("openpilot.tools.clip.run")

    def setup_env(output_path, big=False, speed=1, target_mb=0, duration=0, headless=True):
        # tools/clip/run.py: the recorder writes RECORD_OUTPUT, forced to .mp4
        os.environ.update({"RECORD": "1", "RECORD_OUTPUT": str(Path(output_path).with_suffix(".mp4"))})

    run_mod.setup_env = setup_env
    run_mod.clip = clip_impl
    monkeypatch.setitem(sys.modules, "openpilot.tools.clip.run", run_mod)
    # no openpilot.selfdrive: the plugin-hook block fails to import and is skipped
    monkeypatch.setitem(sys.modules, "openpilot.selfdrive", None)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setattr(os, "chdir", lambda p: None)
    monkeypatch.setattr(sys, "path", list(sys.path))

    data = tmp_path / "realdata"
    (data / f"{LID}--0").mkdir(parents=True)
    out = tmp_path / "cache" / "r_0_60_x.mp4"
    status = tmp_path / "cache" / "r.status.json"
    monkeypatch.setattr(sys, "argv", [
        "render_clip_headless.py", "--route-name", "d|r", "--local-id", LID, "--dongle-id", "d",
        "--data-dir", str(data), "--start", "0", "--end", "60",
        "--output", str(out), "--status-file", str(status)])
    return out, status


def test_recorder_writes_partial_and_renames_on_success(monkeypatch, tmp_path):
    seen = {}

    def clip(**kw):
        rec = os.environ["RECORD_OUTPUT"]
        seen["record_output"] = rec
        seen["final_exists_during_render"] = out.exists()
        Path(rec).write_bytes(b"\0" * 5000)

    out, status = _stub_render_env(monkeypatch, tmp_path, clip)
    render_clip_headless.main()
    assert seen["record_output"] != str(out)
    assert not seen["final_exists_during_render"]
    assert out.stat().st_size == 5000
    assert not Path(seen["record_output"]).exists()
    assert json.loads(status.read_text())["status"] == "complete"


def test_failed_render_removes_partial(monkeypatch, tmp_path):
    seen = {}

    def clip(**kw):
        seen["rec"] = os.environ["RECORD_OUTPUT"]
        Path(seen["rec"]).write_bytes(b"\0" * 5000)
        raise RuntimeError("camera decode failed")

    out, status = _stub_render_env(monkeypatch, tmp_path, clip)
    with pytest.raises(SystemExit):
        render_clip_headless.main()
    assert not Path(seen["rec"]).exists()
    assert not out.exists()
    st = json.loads(status.read_text())
    assert st["status"] == "error" and "camera decode failed" in st["error"]


def test_sys_exit_inside_clip_writes_error_status(monkeypatch, tmp_path):
    """clip() calls sys.exit(1) for "No messages to render" (and SIGTERM raises SystemExit)."""
    def clip(**kw):
        sys.exit(1)

    out, status = _stub_render_env(monkeypatch, tmp_path, clip)
    with pytest.raises(SystemExit):
        render_clip_headless.main()
    assert json.loads(status.read_text())["status"] == "error"


def test_partial_naming_matches_handler(tmp_path):
    out = tmp_path / "x_0_60_tag.mp4"
    assert render_clip_headless._partial_output(str(out)) == str(hud_mod._partial_path(out))


def test_render_script_needs_raylib_nb_not_pyray(monkeypatch, tmp_path):
    """v1.0 has raylib_nb; the old `raylib` (pyray) package is not what the UI uses."""
    (tmp_path / "openpilot/selfdrive/ui").mkdir(parents=True)
    (tmp_path / "openpilot/selfdrive/ui/ui.py").write_text("")
    monkeypatch.setattr(hud_mod, "OPENPILOT_DIR", tmp_path)
    monkeypatch.setitem(sys.modules, "raylib", types.ModuleType("raylib"))
    monkeypatch.setitem(sys.modules, "raylib_nb", None)  # import raises ImportError
    assert hud_mod._get_render_script() is None
    monkeypatch.setitem(sys.modules, "raylib_nb", types.ModuleType("raylib_nb"))
    assert hud_mod._get_render_script() == hud_mod.RENDER_SCRIPT_HEADLESS


def _stub_hook_registry(monkeypatch):
    """openpilot.selfdrive.plugins.hooks / plugin_bus as plain stubs."""
    registered = []
    for name in ("openpilot.selfdrive", "openpilot.selfdrive.plugins"):
        m = types.ModuleType(name)
        m.__path__ = []
        monkeypatch.setitem(sys.modules, name, m)
    hooks_mod = types.ModuleType("openpilot.selfdrive.plugins.hooks")
    hooks_mod.hooks = SimpleNamespace(
        _hooks={}, _loaded=False,
        register=lambda hook, plugin, fn, priority: registered.append((hook, plugin)))
    monkeypatch.setitem(sys.modules, "openpilot.selfdrive.plugins.hooks", hooks_mod)
    bus = types.ModuleType("openpilot.selfdrive.plugins.plugin_bus")
    bus.PluginSub = object
    monkeypatch.setitem(sys.modules, "openpilot.selfdrive.plugins.plugin_bus", bus)
    return registered


def test_progress_hook_registered_when_plugins_dir_is_missing(monkeypatch, tmp_path):
    """A missing plugins-runtime dir (a PC, a fresh install) must not take the
    live preview and progress hook down with it."""
    registered = []

    def clip(**kw):
        registered.extend(_registered)
        Path(os.environ["RECORD_OUTPUT"]).write_bytes(b"\0" * 5000)

    out, status = _stub_render_env(monkeypatch, tmp_path, clip)
    _registered = _stub_hook_registry(monkeypatch)
    monkeypatch.setattr(render_clip_headless, "PLUGINS_RUNTIME_DIR", str(tmp_path / "no-such-dir"))
    render_clip_headless.main()
    assert ("ui.post_end_drawing", "cod_progress") in registered
    assert json.loads(status.read_text())["status"] == "complete"


def test_render_selects_headless_raylib_backend(monkeypatch, tmp_path):
    seen = {}

    def clip(**kw):
        seen["backend"] = os.environ.get("RAYLIB_BACKEND")
        Path(os.environ["RECORD_OUTPUT"]).write_bytes(b"\0" * 5000)

    _stub_render_env(monkeypatch, tmp_path, clip)
    monkeypatch.setenv("RAYLIB_BACKEND", "comma")
    render_clip_headless.main()
    assert seen["backend"] == "headless"


# ─── 11. catpilot's lazy loader must not re-load every plugin ───────

CATPILOT_HOOKS = Path("/home/oxygen/catpilot-dev/catpilot/openpilot/selfdrive/plugins/hooks.py")


@pytest.mark.skipif(not CATPILOT_HOOKS.is_file(), reason="catpilot checkout not available")
def test_allow_list_survives_first_hooks_run(monkeypatch, tmp_path):
    def pkg(name):
        m = types.ModuleType(name)
        m.__path__ = []
        monkeypatch.setitem(sys.modules, name, m)

    for name in ("openpilot", "openpilot.common", "openpilot.selfdrive", "openpilot.selfdrive.plugins"):
        pkg(name)
    swaglog = types.ModuleType("openpilot.common.swaglog")
    swaglog.cloudlog = SimpleNamespace(info=lambda *a: None, error=lambda *a: None,
                                       exception=lambda *a: None, warning=lambda *a: None)
    monkeypatch.setitem(sys.modules, "openpilot.common.swaglog", swaglog)
    spec = importlib.util.spec_from_file_location("openpilot.selfdrive.plugins.hooks", CATPILOT_HOOKS)
    hooks_module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "openpilot.selfdrive.plugins.hooks", hooks_module)
    spec.loader.exec_module(hooks_module)
    hooks = hooks_module.hooks

    # Stand-in for registry.PluginRegistry: load_enabled() registers every
    # enabled plugin's hooks, as catpilot's does.
    registry = types.ModuleType("openpilot.selfdrive.plugins.registry")

    class PluginRegistry:
        def discover(self):
            return []

        def load_enabled(self):
            hooks.register("ui.render_overlay", "screen_capture", lambda v: v, 50)
            hooks.register("ui.render_overlay", "codtest_overlay", lambda v: v, 50)

    registry.PluginRegistry = PluginRegistry
    monkeypatch.setitem(sys.modules, "openpilot.selfdrive.plugins.registry", registry)

    plugins = tmp_path / "plugins-runtime"
    for name in ("codtest_overlay", "screen_capture"):
        (plugins / name).mkdir(parents=True)
        (plugins / name / "plugin.json").write_text(json.dumps({"hooks": {
            "ui.render_overlay": {"module": "draw", "function": "draw"}}}))
    (plugins / "screen_capture" / "draw.py").write_text("def draw(v):\n    return v\n")
    # like a plugin hook module importing its sibling: a bare import of a sibling module at call time
    (plugins / "codtest_overlay" / "draw.py").write_text(
        "def draw(v):\n    from codtest_sibling import VALUE\n    return VALUE\n")
    (plugins / "codtest_overlay" / "codtest_sibling.py").write_text("VALUE = 'drawn'\n")
    monkeypatch.setattr(sys, "path", [str(plugins)] + sys.path)
    for mod in ("codtest_overlay", "codtest_overlay.draw", "codtest_sibling"):
        monkeypatch.delitem(sys.modules, mod, raising=False)

    render_clip_headless._register_plugin_hooks(hooks, str(plugins))
    assert hooks.run("ui.render_overlay", None) == "drawn"
    assert hooks.get_registered_hooks()["ui.render_overlay"] == ["codtest_overlay"]


# ─── 12. hud_data cache is safe across executor threads ─────────────

def test_hud_data_cache_concurrent_insert(monkeypatch):
    monkeypatch.setattr(hud_data, "_HUD_DATA_CACHE", OrderedDict())
    monkeypatch.setattr(hud_data, "_disk_cache_load", lambda lid, seg: ([], None, None, None))
    paused, inserted = threading.Event(), threading.Event()
    reader = {}

    class PausingLid:
        """A cache key that pauses the seeding scan of the reader thread mid-iteration."""
        def __eq__(self, other):
            if threading.get_ident() == reader.get("ident") and not paused.is_set():
                paused.set()
                inserted.wait(1.0)
            return False

        __hash__ = object.__hash__

    hud_data._HUD_DATA_CACHE[(PausingLid(), 0)] = ([], None, None, None)
    hud_data._HUD_DATA_CACHE[("other", 0)] = ([], None, None, None)
    errors = []

    def run(local_id, seg, is_reader):
        if is_reader:
            reader["ident"] = threading.get_ident()
        store = SimpleNamespace(get_local_id=lambda fn: local_id, resolve_segment_path=lambda *a: None)
        try:
            hud_data._extract_hud_data(store, "fn", seg, seg)
        except Exception as e:
            errors.append(e)

    a = threading.Thread(target=run, args=("lidA", 1, True))
    a.start()
    assert paused.wait(2)
    b = threading.Thread(target=lambda: (run("lidB", 0, False), inserted.set()))
    b.start()
    a.join(5)
    b.join(5)
    assert not errors, errors


# ─── 13. a window ending on a segment boundary parses no extra segment ─

@pytest.mark.asyncio
@pytest.mark.parametrize("start,end,segs", [
    (0, 60, (0, 0)),
    (0, 61, (0, 1)),
    (60, 120, (1, 1)),
    (30, 30, (0, 0)),
])
async def test_hud_data_segment_range(client, start, end, segs):
    calls = []

    def fake_extract(store, fullname, start_seg, end_seg):
        calls.append((start_seg, end_seg))
        return []

    c = await client
    with patch.object(hud_data, "_extract_hud_data", fake_extract):
        resp = await c.get(f"/v1/route/{LID}/hud_data?start={start}&end={end}")
    assert resp.status == 200
    assert calls == [segs]
