"""connectdata must not generate derived files (log parse, ffmpeg) while driving."""
import json
from unittest.mock import patch

import pytest

BODY = {"error": "Vehicle is driving — this action is unavailable onroad", "isOnroad": True}


@pytest.fixture
def onroad(isolate_params):
    (isolate_params / "IsOffroad").write_text("0")


@pytest.fixture
def offroad(isolate_params):
    (isolate_params / "IsOffroad").write_text("1")


@pytest.fixture
def seg(mock_store):
    """(url_prefix, segment_dir) for segment 0 of the first fake route."""
    fullname = next(iter(mock_store.scan()))
    local_id = mock_store.get_local_id(fullname)
    seg_dir = mock_store.data_dir / f"{local_id}--0"
    return f"/connectdata/{fullname}/0", seg_dir


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["coords.json", "events.json"])
async def test_cached_derived_served_onroad(client, onroad, seg, name):
    prefix, d = seg
    (d / name).write_text(json.dumps([{"x": 1}]))
    c = await client
    with patch("handlers.routes._generate_coords_json") as gc, \
            patch("handlers.routes._generate_events_json") as ge:
        resp = await c.get(f"{prefix}/{name}")
        assert resp.status == 200
        assert await resp.json() == [{"x": 1}]
        gc.assert_not_called()
        ge.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["coords.json", "events.json"])
async def test_uncached_derived_refused_onroad(client, onroad, seg, name):
    prefix, d = seg
    (d / "qlog.zst").write_bytes(b"x")
    c = await client
    with patch("handlers.routes._generate_coords_json") as gc, \
            patch("handlers.routes._generate_events_json") as ge:
        resp = await c.get(f"{prefix}/{name}")
        assert resp.status == 409
        assert await resp.json() == BODY
        gc.assert_not_called()
        ge.assert_not_called()
    assert not (d / name).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("query,fname", [("", "sprite.jpg"), ("?t=9", "sprite_9.jpg")])
async def test_existing_sprite_served_onroad(client, onroad, seg, query, fname):
    prefix, d = seg
    (d / "qcamera.ts").write_bytes(b"ts")
    (d / fname).write_bytes(b"\xff" * 2000)
    c = await client
    with patch("handlers.routes.subprocess.run") as run:
        resp = await c.get(f"{prefix}/sprite.jpg{query}")
        assert resp.status == 200
        assert resp.content_type == "image/jpeg"
        run.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?t=9"])
async def test_missing_sprite_refused_onroad(client, onroad, seg, query):
    prefix, d = seg
    (d / "qcamera.ts").write_bytes(b"ts")
    c = await client
    with patch("handlers.routes.subprocess.run") as run:
        resp = await c.get(f"{prefix}/sprite.jpg{query}")
        assert resp.status == 409
        assert await resp.json() == BODY
        run.assert_not_called()


@pytest.mark.asyncio
async def test_raw_file_unchanged_onroad(client, onroad, seg):
    prefix, d = seg
    (d / "qcamera.ts").write_bytes(b"ts")
    c = await client
    resp = await c.get(f"{prefix}/qcamera.ts")
    assert resp.status == 200


@pytest.mark.asyncio
async def test_offroad_still_generates_derived(client, offroad, seg):
    prefix, d = seg
    (d / "qlog.zst").write_bytes(b"x")
    c = await client
    with patch("handlers.routes._generate_coords_json", return_value=[{"lat": 1}]) as gc:
        resp = await c.get(f"{prefix}/coords.json")
        assert resp.status == 200
        assert await resp.json() == [{"lat": 1}]
        gc.assert_called_once()


@pytest.mark.asyncio
async def test_offroad_still_runs_ffmpeg_for_sprite(client, offroad, seg):
    prefix, d = seg
    (d / "qcamera.ts").write_bytes(b"ts")

    def fake_run(cmd, **kw):
        (d / "sprite.jpg").write_bytes(b"\xff" * 2000)
        return type("P", (), {"returncode": 0})()

    c = await client
    with patch("handlers.routes.subprocess.run", side_effect=fake_run) as run:
        resp = await c.get(f"{prefix}/sprite.jpg")
        assert resp.status == 200
        run.assert_called()
