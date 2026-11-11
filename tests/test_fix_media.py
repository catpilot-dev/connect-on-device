"""Regression tests for handlers/media.py: MJPEG onroad stop, HLS generation and
eviction, screenshot EXIF time/camera, live-segment mux caching, dead code."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from handlers import media  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")

ROUTE_QCAM = "00000042--abc123"   # two segments with qcamera.ts
ROUTE_FCAM = "00000100--def456"   # one segment with fcamera.hevc


def _make_ts(path: Path, seconds: int):
    subprocess.run([
        FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=20",
        "-t", str(seconds), "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p",
        "-f", "mpegts", str(path),
    ], check=True, timeout=120)


@pytest.fixture(scope="session")
def ts_files(tmp_path_factory):
    if FFMPEG is None:
        pytest.skip("ffmpeg not installed")
    d = tmp_path_factory.mktemp("media")
    short, long_ = d / "short.ts", d / "long.ts"
    _make_ts(short, 3)
    _make_ts(long_, 60)
    return {"short": short, "long": long_}


@pytest.fixture
def media_env(tmp_path, monkeypatch):
    cache = tmp_path / "cod_cache"
    cache.mkdir()
    monkeypatch.setattr(media, "COD_CACHE_DIR", str(cache))
    monkeypatch.setattr(media, "FCAMERA_CACHE_DIR", str(cache))
    monkeypatch.setattr(media, "HLS_CACHE_DIR", cache / "qcamera_hls")
    monkeypatch.setattr(media, "FRAME_TIMES_CACHE_DIR", cache / "frame_times")
    if FFMPEG:
        monkeypatch.setattr(media, "FFMPEG_BIN", FFMPEG)
    return cache


def _install_qcamera(store, ts: Path):
    for seg in (0, 1):
        shutil.copy(ts, store.data_dir / f"{ROUTE_QCAM}--{seg}" / "qcamera.ts")


def _set_onroad(params_dir: Path):
    (params_dir / "IsOnroad").write_text("1")
    (params_dir / "IsOffroad").write_text("0")


# ─── 1 + 2: MJPEG stream ─────────────────────────────────────────────

@needs_ffmpeg
@pytest.mark.asyncio
async def test_mjpeg_stream_stops_when_car_goes_onroad(client, mock_store, media_env,
                                                       ts_files, isolate_params):
    _install_qcamera(mock_store, ts_files["long"])
    c = await client
    resp = await c.get(f"/v1/route/{ROUTE_QCAM}/mjpeg?t=0&fps=20")
    assert resp.status == 200
    first = await resp.content.read(4096)
    assert first.startswith(b"--mjpegframe")

    _set_onroad(isolate_params)
    # 60 s of footage at real-time pacing: without an in-loop check this
    # would run on for the rest of the route.
    await asyncio.wait_for(resp.read(), timeout=5)
    assert list(media_env.glob("mjpeg_concat_*")) == []  # the cleanup in finally ran


@needs_ffmpeg
@pytest.mark.asyncio
async def test_mjpeg_cleanup_completes_when_client_disconnects(client, mock_store, media_env,
                                                              ts_files):
    _install_qcamera(mock_store, ts_files["long"])
    c = await client
    resp = await c.get(f"/v1/route/{ROUTE_QCAM}/mjpeg?t=0&fps=20")
    await resp.content.read(4096)
    await asyncio.sleep(0.5)  # let ffmpeg fill the pipe so the reader pauses
    resp.close()
    for _ in range(50):
        if not list(media_env.glob("mjpeg_concat_*")):
            break
        await asyncio.sleep(0.1)
    assert list(media_env.glob("mjpeg_concat_*")) == []


@needs_ffmpeg
@pytest.mark.asyncio
async def test_mjpeg_ffmpeg_stderr_not_piped_and_no_start_header(client, mock_store, media_env,
                                                                 ts_files, monkeypatch):
    _install_qcamera(mock_store, ts_files["short"])
    real = asyncio.create_subprocess_exec
    seen = {}

    async def spy(*args, **kwargs):
        seen.update(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(media.asyncio, "create_subprocess_exec", spy)
    c = await client
    resp = await c.get(f"/v1/route/{ROUTE_QCAM}/mjpeg?t=0&fps=20&speed=4")
    assert resp.status == 200
    assert "X-Start-Time" not in resp.headers
    await resp.read()
    assert seen["stderr"] == asyncio.subprocess.DEVNULL


@pytest.mark.asyncio
async def test_mjpeg_concat_file_removed_when_spawn_fails(client, mock_store, media_env,
                                                          monkeypatch):
    async def boom(*args, **kwargs):
        raise OSError("ffmpeg missing")

    monkeypatch.setattr(media.asyncio, "create_subprocess_exec", boom)
    c = await client
    resp = await c.get(f"/v1/route/{ROUTE_QCAM}/mjpeg")
    assert resp.status == 500
    assert list(media_env.glob("mjpeg_concat_*")) == []


# ─── 3: HLS generation race ──────────────────────────────────────────

class _Store:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)

    def get_local_id(self, fullname):
        return ROUTE_QCAM


@needs_ffmpeg
def test_hls_concurrent_first_requests_generate_once(tmp_path, media_env, ts_files, monkeypatch):
    for seg in (0, 1):
        d = tmp_path / "data" / f"{ROUTE_QCAM}--{seg}"
        d.mkdir(parents=True)
        shutil.copy(ts_files["short"], d / "qcamera.ts")
    store = _Store(tmp_path / "data")

    real_run = subprocess.run
    calls = []

    def slow_run(*args, **kwargs):
        calls.append(args)
        time.sleep(0.3)  # widen the window two first requests share
        return real_run(*args, **kwargs)

    monkeypatch.setattr(media.subprocess, "run", slow_run)
    results = {}

    def go(k):
        try:
            results[k] = media._generate_hls_segments(store, "x")
        except Exception as e:  # pragma: no cover - the failure being guarded against
            results[k] = e

    threads = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    out_dir = media.HLS_CACHE_DIR / ROUTE_QCAM
    assert results == {0: out_dir, 1: out_dir}
    assert len(calls) == 1
    assert (out_dir / "index.m3u8").exists()


# ─── 4: HLS eviction ─────────────────────────────────────────────────

@needs_ffmpeg
@pytest.mark.asyncio
async def test_hls_manifest_not_cached_by_browser(client, mock_store, media_env, ts_files):
    _install_qcamera(mock_store, ts_files["short"])
    c = await client
    resp = await c.get(f"/v1/route/{ROUTE_QCAM}/qcamera.m3u8")
    assert resp.status == 200
    assert "no-cache" in resp.headers["Cache-Control"]
    assert "max-age=86400" not in resp.headers["Cache-Control"]


@needs_ffmpeg
@pytest.mark.asyncio
async def test_hls_manifest_hit_makes_route_newest_for_eviction(client, mock_store, media_env,
                                                                ts_files):
    _install_qcamera(mock_store, ts_files["short"])
    c = await client
    assert (await c.get(f"/v1/route/{ROUTE_QCAM}/qcamera.m3u8")).status == 200
    a = media.HLS_CACHE_DIR / ROUTE_QCAM
    old = time.time() - 3600
    os.utime(a, (old, old))
    b = media.HLS_CACHE_DIR / ROUTE_FCAM  # another route viewed after A
    b.mkdir()
    # Pinned in the past: a directory made in the same clock tick as the hit
    # below would tie with it.
    os.utime(b, (old + 1800, old + 1800))

    resp = await c.get(f"/v1/route/{ROUTE_QCAM}/qcamera.m3u8")
    assert resp.status == 200
    # storage_management keeps only the newest directory by mtime
    newest = max(media.HLS_CACHE_DIR.iterdir(), key=lambda d: d.stat().st_mtime)
    assert newest == a


@needs_ffmpeg
@pytest.mark.asyncio
async def test_hls_segment_regenerated_after_eviction(client, mock_store, media_env, ts_files):
    _install_qcamera(mock_store, ts_files["short"])
    c = await client
    resp = await c.get(f"/v1/route/{ROUTE_QCAM}/qcamera.m3u8")
    assert resp.status == 200
    seg_urls = [l for l in (await resp.text()).splitlines() if l and not l.startswith("#")]
    assert seg_urls

    shutil.rmtree(media.HLS_CACHE_DIR / ROUTE_QCAM)  # cleanup evicted it mid-playback

    for path in [f"/v1/route/{ROUTE_QCAM}/qcamera_hls/init.mp4", seg_urls[0]]:
        r = await c.get(path)
        assert r.status == 200, path
        assert len(await r.read()) > 0


@needs_ffmpeg
@pytest.mark.asyncio
async def test_hls_segment_still_404_when_it_does_not_exist(client, mock_store, media_env,
                                                            ts_files):
    _install_qcamera(mock_store, ts_files["short"])
    c = await client
    r = await c.get(f"/v1/route/{ROUTE_QCAM}/qcamera_hls/seg999.m4s")
    assert r.status == 404


@pytest.mark.asyncio
async def test_hls_ts_segment_name_rejected(client, mock_store, media_env):
    c = await client
    r = await c.get(f"/v1/route/{ROUTE_QCAM}/qcamera_hls/seg000.ts")
    assert r.status == 400


# ─── 5: screenshot / frame EXIF time ─────────────────────────────────

def _capture_exif(monkeypatch):
    captured = {}

    def fake_add_exif(frame_bytes, gps, calibration, timestamp, route_ref, *rest):
        captured["timestamp"] = timestamp
        return frame_bytes

    monkeypatch.setattr(media, "_add_exif", fake_add_exif)
    monkeypatch.setattr(media, "_extract_frame", lambda path, offset: b"jpeg")
    return captured


def _write_frame_times(base: float) -> list:
    times = [base + i * 0.05 for i in range(1200)]
    media.FRAME_TIMES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (media.FRAME_TIMES_CACHE_DIR / f"{ROUTE_FCAM}--0.json").write_text(json.dumps(times))
    return times


@pytest.mark.asyncio
async def test_screenshot_time_is_frame_capture_time(client, mock_store, media_env, monkeypatch):
    captured = _capture_exif(monkeypatch)
    create_time = mock_store.get_route(ROUTE_FCAM)["create_time"]
    times = _write_frame_times(create_time - 37.0)  # first GPS fix came 37 s into the route
    c = await client
    resp = await c.post(f"/v1/route/{ROUTE_FCAM}/screenshot", json={"time": 12.5})
    assert resp.status == 200
    assert captured["timestamp"] == times[250]


@pytest.mark.asyncio
async def test_frame_time_is_frame_capture_time(client, mock_store, media_env, monkeypatch):
    captured = _capture_exif(monkeypatch)
    create_time = mock_store.get_route(ROUTE_FCAM)["create_time"]
    times = _write_frame_times(create_time - 37.0)
    c = await client
    resp = await c.get(f"/v1/route/{ROUTE_FCAM}/frame?t=12.5")
    assert resp.status == 200
    assert captured["timestamp"] == times[250]


@pytest.mark.asyncio
async def test_screenshot_time_falls_back_without_frame_times(client, mock_store, media_env,
                                                              monkeypatch):
    captured = _capture_exif(monkeypatch)
    monkeypatch.setattr(media, "_frame_times_cached", lambda *a: None)
    create_time = mock_store.get_route(ROUTE_FCAM)["create_time"]
    c = await client
    resp = await c.post(f"/v1/route/{ROUTE_FCAM}/screenshot", json={"time": 12.5})
    assert resp.status == 200
    assert captured["timestamp"] == create_time + 12.5


# ─── 6: screenshot EXIF camera ───────────────────────────────────────

@pytest.fixture
def fake_pil(monkeypatch):
    """Minimal PIL stand-in: 'saving' writes the EXIF dict as JSON."""

    class Exif(dict):
        def get_ifd(self, key):
            return self.setdefault(key, {})

        def tobytes(self):
            return json.dumps(self, default=str).encode()

    class Img:
        def getexif(self):
            return Exif()

        def save(self, buf, format=None, quality=None, exif=b""):
            buf.write(exif)

    tags = types.SimpleNamespace
    pil = types.ModuleType("PIL")
    image = types.ModuleType("PIL.Image")
    image.open = lambda f: Img()
    exiftags = types.ModuleType("PIL.ExifTags")
    exiftags.IFD = tags(GPSInfo="GPSInfo")
    exiftags.GPS = tags(**{k: k for k in (
        "GPSLatitudeRef", "GPSLatitude", "GPSLongitudeRef", "GPSLongitude",
        "GPSImgDirectionRef", "GPSImgDirection", "GPSSpeedRef", "GPSSpeed")})
    exiftags.Base = tags(DateTimeOriginal="DateTimeOriginal", UserComment="UserComment",
                         ImageDescription="ImageDescription")
    tiff = types.ModuleType("PIL.TiffImagePlugin")
    tiff.IFDRational = lambda *a: list(a)
    pil.Image, pil.ExifTags, pil.TiffImagePlugin = image, exiftags, tiff
    for name, mod in (("PIL", pil), ("PIL.Image", image), ("PIL.ExifTags", exiftags),
                      ("PIL.TiffImagePlugin", tiff)):
        monkeypatch.setitem(sys.modules, name, mod)


async def _screenshot_meta(c, mock_store, camera):
    seg = mock_store.data_dir / f"{ROUTE_FCAM}--0"
    (seg / "ecamera.hevc").write_bytes(b"")
    (seg / "dcamera.hevc").write_bytes(b"")
    (seg / "calibration.json").write_text(json.dumps({"rpyCalib": [0.0, 0.02, 0.01],
                                                      "height": [1.3]}))
    mock_store.scan(force=True)
    resp = await c.post(f"/v1/route/{ROUTE_FCAM}/screenshot", json={"time": 5, "camera": camera})
    assert resp.status == 200
    exif = json.loads(await resp.read())
    return json.loads(exif["UserComment"])


@pytest.mark.asyncio
@pytest.mark.parametrize("camera", ["ecamera", "dcamera"])
async def test_screenshot_exif_omits_road_camera_facts_for_other_cameras(
        client, mock_store, media_env, monkeypatch, fake_pil, camera):
    monkeypatch.setattr(media, "_extract_frame", lambda path, offset: b"jpeg")
    monkeypatch.setattr(media, "_frame_times_cached", lambda *a: None)
    c = await client
    meta = await _screenshot_meta(c, mock_store, camera)
    assert "pose" not in meta
    assert meta.get("camera", {}).get("model") != "AR0231"
    assert "focal_length_px" not in meta.get("camera", {})


@pytest.mark.asyncio
async def test_screenshot_exif_keeps_road_camera_facts(client, mock_store, media_env, monkeypatch,
                                                       fake_pil):
    monkeypatch.setattr(media, "_extract_frame", lambda path, offset: b"jpeg")
    monkeypatch.setattr(media, "_frame_times_cached", lambda *a: None)
    c = await client
    meta = await _screenshot_meta(c, mock_store, "fcamera")
    assert meta["camera"]["model"] == "AR0231"
    assert meta["pose"]["height_m"] == 1.3


# ─── 7: live-segment mux caching ─────────────────────────────────────

def _fake_mux(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        src = cmd[cmd.index("-i") + 1]
        shutil.copy(src, cmd[-1])
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(media.subprocess, "run", run)
    return calls


def test_mux_of_growing_segment_is_not_served_truncated(tmp_path, media_env, monkeypatch):
    _fake_mux(monkeypatch)
    hevc = tmp_path / "fcamera.hevc"
    hevc.write_bytes(b"A" * 100)           # segment still being recorded
    first = media._mux_hevc(str(hevc))
    assert Path(first).read_bytes() == b"A" * 100

    with open(hevc, "ab") as f:
        f.write(b"B" * 100)                # ... and it grew since
    second = media._mux_hevc(str(hevc))
    assert Path(second).read_bytes() == b"A" * 100 + b"B" * 100


def test_mux_of_settled_segment_is_cached(tmp_path, media_env, monkeypatch):
    calls = _fake_mux(monkeypatch)
    hevc = tmp_path / "fcamera.hevc"
    hevc.write_bytes(b"A" * 100)
    old = time.time() - 3600
    os.utime(hevc, (old, old))
    assert media._mux_hevc(str(hevc)) == media._mux_hevc(str(hevc))
    assert len(calls) == 1


# ─── 8: leftovers ────────────────────────────────────────────────────

def test_mux_fcamera_duplicate_removed():
    assert not hasattr(media, "_mux_fcamera")


def test_extract_frame_uses_shared_mux(monkeypatch):
    muxed = []
    monkeypatch.setattr(media, "_mux_hevc", lambda path, fps=20: muxed.append(path) or "x.mp4")
    monkeypatch.setattr(media, "_mux_fcamera", lambda path: "fcam.mp4", raising=False)

    class Cap:
        def __init__(self, path):
            self.path = path

        def set(self, *a):
            pass

        def read(self):
            return True, object()

        def release(self):
            pass

    cv2 = types.ModuleType("cv2")
    cv2.VideoCapture = Cap
    cv2.CAP_PROP_POS_MSEC = 0
    cv2.IMWRITE_JPEG_QUALITY = 1
    cv2.imencode = lambda ext, frame, params: (True, types.SimpleNamespace(tobytes=lambda: b"j"))
    monkeypatch.setitem(sys.modules, "cv2", cv2)

    assert media._extract_frame("/data/x/fcamera.hevc", 1.0) == b"j"
    assert muxed == ["/data/x/fcamera.hevc"]
