"""Regression tests for screenshot worker fixes: onroad stop, late GPS anchor, capture epochs."""
import asyncio
import signal
import time

import pytest

import handlers  # noqa: F401  importing screenshot_worker first trips the handlers -> clips import cycle
import screenshot_worker as sw
from tests.test_screenshot_worker import REAL_EPOCH, StubStore

FAKE_RENDER = """\
import os, sys, time
time.sleep(float(os.environ.get("FAKE_RENDER_SLEEP", "5")))
sys.stderr.write("x" * int(os.environ.get("FAKE_RENDER_STDERR_BYTES", "0")) + "render boom")
sys.stderr.flush()
sys.exit(int(os.environ.get("FAKE_RENDER_EXIT", "0")))
"""


@pytest.fixture
def render_env(tmp_path, monkeypatch):
    script = tmp_path / "fake_render.py"
    script.write_text(FAKE_RENDER)
    monkeypatch.setattr(sw, "RENDER_SCRIPT", script)
    monkeypatch.setattr(sw, "PYTHON_BIN", str(tmp_path / "no-such-python"))   # use sys.executable
    monkeypatch.setattr(sw, "SCREENSHOTS_DIR", str(tmp_path / "shots"))
    monkeypatch.setattr(sw, "COD_HUD_CACHE_DIR", str(tmp_path / "hud_cache"))
    monkeypatch.setattr(sw, "RENDER_POLL_SEC", 0.05, raising=False)
    procs, spawn = [], asyncio.create_subprocess_exec
    async def spy(*args, **kwargs):
        procs.append(await spawn(*args, **kwargs))
        return procs[-1]
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    store = StubStore()
    store.data_dir = tmp_path / "data"
    return store, procs


JOB = {"lid": "aaaa--11", "dongle_id": "dongle", "fullname": "dongle/aaaa--11",
       "offset_ms": 12_345, "epoch": REAL_EPOCH + 12.345, "filename": "capture_x.png"}


def _onroad_after(monkeypatch, sec):
    t_on = time.monotonic() + sec
    monkeypatch.setattr(sw, "is_onroad", lambda: time.monotonic() >= t_on)


# ── 1. a render in flight stops when the car goes onroad ────────────

@pytest.mark.asyncio
async def test_render_is_killed_and_reaped_when_the_car_goes_onroad(render_env, monkeypatch):
    store, procs = render_env
    _onroad_after(monkeypatch, 0.3)
    t0 = time.monotonic()
    result = await sw._render_one(store, JOB)
    assert time.monotonic() - t0 < 2.0              # not the full 5 s render
    assert result is None                            # neither success nor a failed attempt
    assert procs[0].returncode == -signal.SIGKILL    # killed and reaped


@pytest.mark.asyncio
async def test_onroad_stop_leaves_the_tap_pending_and_uncounted(render_env, monkeypatch):
    store, procs = render_env
    store.add_route("aaaa--11")
    store._metadata["aaaa--11"]["hud_capture_state"] = {
        "scanned_segs": [0],
        "bookmarks": {"12345": {"status": "pending", "attempts": 0, "epoch": JOB["epoch"]}}}
    store._save_metadata = lambda: None
    monkeypatch.setattr(sw, "CYCLE_SEC", 0)
    monkeypatch.setattr(sw, "_user_render_busy", lambda: False)
    monkeypatch.setattr(sw, "_collect_pending", lambda s: ([dict(JOB)], False))
    _onroad_after(monkeypatch, 0.3)
    done = asyncio.Event()
    real_render = sw._render_one
    async def render(*a):
        try:
            return await real_render(*a)
        finally:
            done.set()
    monkeypatch.setattr(sw, "_render_one", render)
    t0 = time.monotonic()
    task = asyncio.create_task(sw.screenshot_worker({"store": store}))
    await asyncio.wait_for(done.wait(), timeout=10)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - t0 < 2.0
    entry = store._metadata["aaaa--11"]["hud_capture_state"]["bookmarks"]["12345"]
    assert entry["status"] == "pending" and entry["attempts"] == 0 and "error" not in entry


@pytest.mark.asyncio
async def test_cancelled_render_is_reaped(render_env, monkeypatch):
    store, procs = render_env
    monkeypatch.setattr(sw, "is_onroad", lambda: False)
    task = asyncio.create_task(sw._render_one(store, JOB))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert procs[0].returncode == -signal.SIGKILL    # reaped before the cancel propagates


@pytest.mark.asyncio
async def test_failed_render_reports_stderr_without_blocking_on_the_pipe(render_env, monkeypatch):
    store, procs = render_env
    monkeypatch.setattr(sw, "is_onroad", lambda: False)
    monkeypatch.setenv("FAKE_RENDER_SLEEP", "0.1")
    monkeypatch.setenv("FAKE_RENDER_STDERR_BYTES", str(512 * 1024))   # far past a pipe buffer
    monkeypatch.setenv("FAKE_RENDER_EXIT", "1")
    ok, err = await asyncio.wait_for(sw._render_one(store, JOB), timeout=10)
    assert ok is False and err.endswith("render boom") and len(err) <= 300


@pytest.mark.asyncio
async def test_render_timeout_still_kills(render_env, monkeypatch):
    store, procs = render_env
    monkeypatch.setattr(sw, "is_onroad", lambda: False)
    monkeypatch.setattr(sw, "RENDER_TIMEOUT", 0.3)
    assert await asyncio.wait_for(sw._render_one(store, JOB), timeout=5) == (False, "render timeout")
    assert procs[0].returncode == -signal.SIGKILL


# ── 5. the GPS anchor is searched past the first three segments ─────

def test_first_fix_in_segment_4_still_dates_early_taps(monkeypatch):
    store = StubStore()
    store.add_route("late--gps", segs=tuple(range(6)))
    monkeypatch.setattr(sw, "is_onroad", lambda: False)
    monkeypatch.setattr(sw, "_existing_captures", lambda: [])
    monkeypatch.setattr(sw.RouteStore, "_find_qlog", staticmethod(lambda p: p + "/qlog.zst"))
    seg_of = lambda path: int(path.split("--")[-1].split("/")[0])
    anchor = (10_000_000_000, REAL_EPOCH)            # (logMonoTime, wall) of the first fix
    monkeypatch.setattr(sw, "_gps_anchor", lambda path: anchor if seg_of(path) >= 4 else None)
    def extract(path, seg, gps_anchor=None):          # as log_parser: own fixes, else the anchor
        if seg != 1:
            return []
        return [(65_000, REAL_EPOCH - 200.0 if (seg >= 4 or gps_anchor) else None)]
    monkeypatch.setattr(sw, "_extract_bookmark_epochs", extract)

    jobs, _ = sw._collect_pending(store)

    entry = store._metadata["late--gps"]["hud_capture_state"]["bookmarks"]["65000"]
    assert entry["status"] == "pending" and entry["epoch"] == pytest.approx(REAL_EPOCH - 200.0)
    assert [j["offset_ms"] for j in jobs] == [65_000]


# ── 6. captures are matched by their recorded epoch, not their name ──

@pytest.fixture
def utc_device(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _drive_capture(tmp_path, monkeypatch, store, lid, epoch, lng=120.0):
    """A worker-rendered capture of a tap on a UTC+8 drive, recorded in its route state."""
    shots = tmp_path / "shots"; shots.mkdir(exist_ok=True)
    monkeypatch.setattr(sw, "SCREENSHOTS_DIR", str(shots))
    name = sw._capture_filename(epoch, round(lng / 15))
    (shots / name).write_bytes(b"\x89PNG" + b"\x00" * 2000)
    store._metadata[lid]["hud_capture_state"] = {
        "scanned_segs": [0],
        "bookmarks": {"5000": {"status": "done", "epoch": epoch, "file": name}}}
    return name


def test_capture_from_another_timezone_is_not_a_wrong_match(tmp_path, monkeypatch, utc_device):
    store = StubStore()
    monkeypatch.setattr(sw, "is_onroad", lambda: False)
    store.add_route("east--aa", create_time=REAL_EPOCH - 86_400, lng=120.0)
    e_east = REAL_EPOCH - 86_000.0
    _drive_capture(tmp_path, monkeypatch, store, "east--aa", e_east)
    # A later UTC drive's tap, 8 h + 1 s after the east tap: its own name differs, but the
    # east PNG's name read as device (UTC) time lands 1 s from it.
    store.add_route("west--bb", create_time=REAL_EPOCH, lng=0.0)
    e_west = e_east + 8 * 3600 + 1
    store._metadata["west--bb"]["hud_capture_state"] = {
        "scanned_segs": [0],
        "bookmarks": {"7000": {"status": "pending", "attempts": 0, "epoch": e_west}}}

    jobs, _ = sw._collect_pending(store)

    entry = store._metadata["west--bb"]["hud_capture_state"]["bookmarks"]["7000"]
    assert entry["status"] == "pending" and "file" not in entry
    assert [j["lid"] for j in jobs] == ["west--bb"]


def test_capture_within_the_window_is_found_by_its_recorded_epoch(tmp_path, monkeypatch, utc_device):
    store = StubStore()
    monkeypatch.setattr(sw, "is_onroad", lambda: False)
    store.add_route("east--cc", lng=120.0)
    e1 = REAL_EPOCH + 5.0
    name = _drive_capture(tmp_path, monkeypatch, store, "east--cc", e1)
    bms = store._metadata["east--cc"]["hud_capture_state"]["bookmarks"]
    bms["6500"] = {"status": "pending", "attempts": 0, "epoch": e1 + 1.5}   # a second tap 1.5 s on
    assert sw._capture_filename(e1 + 1.5, 8) != name

    jobs, _ = sw._collect_pending(store)

    assert jobs == []
    assert bms["6500"]["status"] == "done" and bms["6500"]["file"] == name


def test_legacy_plugin_capture_still_matches_by_name(tmp_path, monkeypatch, utc_device):
    store = StubStore()
    monkeypatch.setattr(sw, "is_onroad", lambda: False)
    shots = tmp_path / "shots"; shots.mkdir()
    monkeypatch.setattr(sw, "SCREENSHOTS_DIR", str(shots))
    epoch = REAL_EPOCH + 9.0
    legacy = time.strftime("capture_%Y%m%d_%H%M%S.png", time.localtime(epoch + 1))
    (shots / legacy).write_bytes(b"\x89PNG")
    store.add_route("plug--dd", lng=120.0)
    store._metadata["plug--dd"]["hud_capture_state"] = {
        "scanned_segs": [0],
        "bookmarks": {"9000": {"status": "pending", "attempts": 0, "epoch": epoch}}}

    jobs, _ = sw._collect_pending(store)

    assert jobs == []
    assert store._metadata["plug--dd"]["hud_capture_state"]["bookmarks"]["9000"]["file"] == legacy
