"""Regression tests for clip fixes: recreate race, name length, last-segment length, leftovers."""
import asyncio
import time
from pathlib import Path

import pytest

import clips
from clips import ClipStore, ClipRequestError, available_ranges, build_requests, encode_one
from storage_management import thresholds_for_total
from tests.test_clips_request import FakeStore, _route

FAKE = str(Path(__file__).parent / "fake_encoderd.py")


def _clip(tmp_path, **kw):
    seg = tmp_path / "seg0"; seg.mkdir(exist_ok=True); (seg / "fcamera.hevc").write_bytes(b"\x00")
    c = {"filename": "c.mp4", "status": "encoding", "requested_at": 1.0, "route": "d/x",
         "local_id": "l", "camera": "road", "start_sec": 5.0, "end_sec": 15.0,
         "encode_start_sec": 5.0, "duration_sec": 10, "bitrate_mbps": 8,
         "estimate_bytes": 1, "inputs": [str(seg / "fcamera.hevc")], "error": None, "size": None}
    c.update(kw)
    return c


@pytest.fixture
def cs(tmp_path):
    return ClipStore(str(tmp_path / "cod_clips"))


def _recreate(cs, tmp_path):
    """The user deletes the encoding clip and re-requests it under the same default name."""
    cs.delete("c.mp4")
    new = _clip(tmp_path, status="queued", requested_at=2.0, bitrate_mbps=12)
    cs.write(new)
    return new


def _assert_untouched(cs, new):
    side = cs.read("c.mp4")
    assert side is not None
    assert (side["status"], side["requested_at"], side["bitrate_mbps"], side["error"]) == (
        "queued", 2.0, 12, None)
    assert not cs.mp4_path("c.mp4").exists() and not cs.temp_path("c.mp4").exists()
    assert not cs.lock_path("c.mp4").exists() and not cs.err_path("c.mp4").exists()


# ── 2. delete-then-recreate during an encode ─────────────────────────

@pytest.mark.asyncio
async def test_recreate_before_encoder_exits_is_not_overwritten_with_ready(cs, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "ENCODERD_BIN", FAKE)
    monkeypatch.setenv("FAKE_ENCODERD_SLEEP", "0.6")
    old = _clip(tmp_path); cs.write(old)
    task = asyncio.create_task(encode_one(cs, old, "encoderd", poll_sec=1.0, onroad=lambda: False))
    await asyncio.sleep(0.2)
    new = _recreate(cs, tmp_path)
    assert await task == "deleted"
    _assert_untouched(cs, new)


@pytest.mark.asyncio
async def test_recreate_before_encoder_fails_is_not_overwritten_with_error(cs, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "ENCODERD_BIN", FAKE)
    monkeypatch.setenv("FAKE_ENCODERD_SLEEP", "0.6"); monkeypatch.setenv("FAKE_ENCODERD_EXIT", "1")
    old = _clip(tmp_path); cs.write(old)
    task = asyncio.create_task(encode_one(cs, old, "encoderd", poll_sec=1.0, onroad=lambda: False))
    await asyncio.sleep(0.2)
    new = _recreate(cs, tmp_path)
    assert await task == "deleted"
    _assert_untouched(cs, new)


@pytest.mark.asyncio
async def test_recreate_mid_encode_kills_the_old_encode(cs, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "ENCODERD_BIN", FAKE)
    monkeypatch.setenv("FAKE_ENCODERD_SLEEP", "5")
    old = _clip(tmp_path); cs.write(old)
    task = asyncio.create_task(encode_one(cs, old, "encoderd", poll_sec=0.05, onroad=lambda: False))
    await asyncio.sleep(0.3)
    new = _recreate(cs, tmp_path)
    t0 = time.monotonic()
    assert await task == "deleted"
    assert time.monotonic() - t0 < 2.0          # killed at the next poll, not run to completion
    _assert_untouched(cs, new)


@pytest.mark.asyncio
async def test_recreate_then_onroad_does_not_requeue_the_old_request(cs, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "ENCODERD_BIN", FAKE)
    monkeypatch.setenv("FAKE_ENCODERD_SLEEP", "5")
    old = _clip(tmp_path); cs.write(old)
    state = {"onroad": False}
    task = asyncio.create_task(encode_one(cs, old, "encoderd", poll_sec=0.05,
                                          onroad=lambda: state["onroad"]))
    await asyncio.sleep(0.3)
    new = _recreate(cs, tmp_path)
    state["onroad"] = True
    assert await task == "deleted"
    _assert_untouched(cs, new)


@pytest.mark.asyncio
async def test_recreate_during_a_failed_spawn_is_not_overwritten(cs, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "ENCODERD_BIN", FAKE)
    holder = {}
    async def spawn_fails_after_recreate(*a, **k):
        holder["new"] = _recreate(cs, tmp_path)
        raise OSError(12, "Cannot allocate memory")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_fails_after_recreate)
    old = _clip(tmp_path); cs.write(old)
    assert await encode_one(cs, old, "encoderd", poll_sec=0.05, onroad=lambda: False) == "deleted"
    _assert_untouched(cs, holder["new"])


@pytest.mark.asyncio
async def test_same_request_still_finishes_ready(cs, tmp_path, monkeypatch):
    """The identity check must not mistake the clip's own sidecar for a new request."""
    monkeypatch.setattr(clips, "ENCODERD_BIN", FAKE)
    monkeypatch.setenv("FAKE_ENCODERD_SLEEP", "0.3")
    old = _clip(tmp_path); cs.write(old)
    assert await encode_one(cs, old, "encoderd", poll_sec=0.05, onroad=lambda: False) == "ready"
    assert cs.read("c.mp4")["status"] == "ready"


# ── 3. clip name byte length ─────────────────────────────────────────

@pytest.fixture
def world(tmp_path, monkeypatch):
    route = _route(tmp_path, cams=("fcamera.hevc", "ecamera.hevc", "dcamera.hevc"))
    store = FakeStore(tmp_path)
    cs = ClipStore(str(tmp_path / "cod_clips"))
    monkeypatch.setattr(clips, "segment_frame_count", lambda path: 1200)
    monkeypatch.setattr(clips, "_free_bytes", lambda store: 100 * 1024**3)
    monkeypatch.setattr(clips, "cleanup_thresholds",          # a 64 GiB disk, not the host's
                        lambda store: thresholds_for_total(64 * 1024**3))
    monkeypatch.setattr(clips, "provenance", lambda *a, **k: {"wall_start_epoch": None, "gps": None})
    return route, store, cs


def _body(name, cams=("road",)):
    return {"start_sec": 0, "end_sec": 30, "cameras": list(cams), "name": name}


def test_246_byte_non_ascii_name_is_rejected(world):
    route, store, cs = world
    name = "事" * 82                                  # 246 bytes in UTF-8
    with pytest.raises(ClipRequestError) as e:
        build_requests(route, store, _body(name), cs, now=1.0)
    assert e.value.status == 400


def test_name_too_long_only_with_a_camera_suffix_is_rejected(world):
    route, store, cs = world
    name = "a" * 220
    assert build_requests(route, store, _body(name), cs, now=1.0)
    with pytest.raises(ClipRequestError) as e:
        build_requests(route, store, _body(name, ("road", "driver")), cs, now=1.0)
    assert e.value.status == 400


def test_longest_accepted_name_encodes_even_after_a_collision(world, tmp_path, monkeypatch):
    route, store, cs = world
    longest = None
    for n in range(200, 260):
        try:
            build_requests(route, store, _body("a" * n), cs, now=1.0)
        except ClipRequestError:
            break
        longest = "a" * n
    assert longest is not None
    cs.write(build_requests(route, store, _body(longest), cs, now=1.0)[0])
    clip = build_requests(route, store, _body(longest), cs, now=2.0)[0]   # gets the _2 suffix
    assert clip["filename"] == longest + "_2.mp4"
    cs.write(clip)
    # Every name this clip turns into fits, including encoderd's per-pid spool file.
    for derived in (cs.lock_path(clip["filename"]).name, cs.err_path(clip["filename"]).name,
                    cs.sidecar_path(clip["filename"]).name + ".tmp",
                    cs.sidecar_path(clip["filename"]).name + ".bad",
                    cs.temp_path(clip["filename"]).name + ".encoderd-4194304.tmp"):
        assert len(derived.encode()) <= 255
    monkeypatch.setattr(clips, "ENCODERD_BIN", FAKE)
    assert asyncio.run(encode_one(cs, clip, "encoderd", poll_sec=0.05,
                                  onroad=lambda: False)) == "ready"


@pytest.fixture
def clip_app(app, tmp_path, monkeypatch):
    app["clip_store"] = ClipStore(str(tmp_path / "cod_clips"))
    app["clips_encoder"] = "encoderd"
    monkeypatch.setattr(clips, "segment_frame_count", lambda path: 1200)
    monkeypatch.setattr(clips, "_free_bytes", lambda store: 100 * 1024**3)
    monkeypatch.setattr(clips, "cleanup_thresholds",          # a 64 GiB disk, not the host's
                        lambda store: thresholds_for_total(64 * 1024**3))
    monkeypatch.setattr(clips, "provenance", lambda *a, **k: {"wall_start_epoch": None, "gps": None})
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["a" * 247, "事" * 84, "a" * 260])
async def test_create_with_an_overlong_name_is_400_not_500(aiohttp_client, clip_app, name):
    c = await aiohttp_client(clip_app)
    resp = await c.post("/v1/route/00000100--def456/clips",
                        json={"start_sec": 0, "end_sec": 10, "cameras": ["road"], "name": name})
    assert resp.status == 400
    assert "error" in await resp.json()
    d = clip_app["clip_store"].dir
    assert not d.exists() or list(d.iterdir()) == []


# ── 4. available_ranges ends at the real footage ────────────────────

@pytest.fixture
def counts(monkeypatch):
    """segment_frame_count stub: 39 s in the route's last segment, full elsewhere."""
    calls = []
    def count(path):
        calls.append(path)
        return 780 if Path(path).parent.name.endswith("--22") else 1200
    monkeypatch.setattr(clips, "segment_frame_count", count)
    monkeypatch.setattr(clips, "is_onroad", lambda: False)
    monkeypatch.setattr(clips, "_SEGMENT_SEC_CACHE", {})
    return calls


def test_available_ranges_ends_at_the_short_last_segment(tmp_path, counts):
    route = _route(tmp_path, segs=tuple(range(23)))
    assert available_ranges(route) == {"road": [[0, 1359]], "wide": [[0, 1359]]}
    assert sorted(Path(p).name for p in counts) == ["ecamera.hevc", "fcamera.hevc"]
    assert all(Path(p).parent.name.endswith("--22") for p in counts)   # only the last segment


def test_available_ranges_measures_only_the_last_segment_of_each_camera(tmp_path, counts):
    route = _route(tmp_path, segs=(0, 2, 3, 22), cams=("fcamera.hevc",))
    assert available_ranges(route) == {"road": [[0, 60], [120, 240], [1320, 1359]]}
    assert [Path(p).parent.name[-4:] for p in counts] == ["--22"]


def test_available_ranges_does_not_remeasure_an_unchanged_file(tmp_path, counts):
    route = _route(tmp_path, segs=(0, 22), cams=("fcamera.hevc",))
    available_ranges(route); available_ranges(route)
    assert len(counts) == 1                     # recent mtime: segment_frame_count would not cache it
    p = Path(route["_segments"][-1]["path"]) / "fcamera.hevc"
    p.write_bytes(b"\x00\x00")                  # still growing
    available_ranges(route)
    assert len(counts) == 2


def test_available_ranges_falls_back_to_nominal_when_unmeasurable(tmp_path, monkeypatch):
    def fail(path):
        raise ClipRequestError(409, "Cannot read footage length: boom")
    monkeypatch.setattr(clips, "segment_frame_count", fail)
    monkeypatch.setattr(clips, "is_onroad", lambda: False)
    monkeypatch.setattr(clips, "_SEGMENT_SEC_CACHE", {})
    route = _route(tmp_path, segs=(0, 1, 2), cams=("fcamera.hevc",))
    assert available_ranges(route) == {"road": [[0, 180]]}


def test_available_ranges_does_not_measure_onroad(tmp_path, counts, monkeypatch):
    route = _route(tmp_path, segs=(0, 22), cams=("fcamera.hevc",))
    monkeypatch.setattr(clips, "is_onroad", lambda: True)
    assert available_ranges(route) == {"road": [[0, 60], [1320, 1380]]}
    assert counts == []


# ── 6. leftovers ─────────────────────────────────────────────────────

def test_init_encoder_returns_the_probe_without_a_module_global(monkeypatch):
    monkeypatch.setattr(clips, "probe_encoder", lambda b: "encoderd" if b == "/x" else "none")
    assert clips.init_encoder("/x") == "encoderd"
    assert not hasattr(clips, "ENCODER")
    assert not hasattr(clips, "BOOKMARK_PAD_SEC")
