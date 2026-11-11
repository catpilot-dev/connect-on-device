"""Route handler fixes: streamed download, engagement churn, segment gaps,
routes without GPS time, bad input, and the shared segment-spec parser."""

import asyncio
import io
import json
import os
import shutil
import sys
import tarfile
import threading
import tracemalloc
from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handlers.routes as hr
import storage_management

LID = "00000042--abc123"


def _counting(store):
    """Patch the store's rebuild/save and the engagement compute with counters."""
    calls = {"eng": 0, "rebuild": 0, "save": 0}
    orig_eng = hr._route_engaged_distance
    orig_rebuild = store._rebuild_routes
    orig_save = store._save_metadata

    def eng(*a):
        calls["eng"] += 1
        return orig_eng(*a)

    def rebuild():
        calls["rebuild"] += 1
        orig_rebuild()

    def save():
        calls["save"] += 1
        orig_save()

    patches = [patch.object(hr, "_route_engaged_distance", eng),
               patch.object(store, "_rebuild_routes", rebuild),
               patch.object(store, "_save_metadata", save)]
    return calls, patches


@pytest.fixture(autouse=True)
def no_geocode(mock_store):
    """Route views kick off a background reverse geocode (network + its own save)."""
    with patch.object(mock_store, "geocode_route", lambda lid: False):
        yield


def _write_events(store, lid, segs, events=None):
    for seg in segs:
        (store.data_dir / f"{lid}--{seg}" / "events.json").write_text(json.dumps(events or []))


# ─── Item 1: streamed download ───────────────────────────────────────

class TestDownloadStreaming:
    @pytest.mark.asyncio
    async def test_memory_bounded_by_chunk(self, client, mock_store, monkeypatch, tmp_path):
        size = 16 * 1024 * 1024
        payload = {}
        for seg in (0, 1):
            data = os.urandom(size)
            payload[seg] = data
            (mock_store.data_dir / f"{LID}--{seg}" / "qcamera.ts").write_bytes(data)
        del data
        cap = 64 * 1024
        monkeypatch.setattr(storage_management, "DOWNLOAD_CHUNK", cap)

        sizes = []
        orig_write = web.StreamResponse.write

        async def rec_write(self, data):
            sizes.append(len(data))
            return await orig_write(self, data)

        monkeypatch.setattr(web.StreamResponse, "write", rec_write)
        out = tmp_path / "dl.tar.gz"
        c = await client

        tracemalloc.start()
        try:
            resp = await c.get(f"/v1/route/{LID}/download?files=qcamera")
            assert resp.status == 200
            with open(out, "wb") as f:
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    f.write(chunk)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert resp.headers["Content-Type"] == "application/gzip"
        assert resp.headers["Content-Disposition"] == f'attachment; filename="{LID}.tar.gz"'
        assert sizes, "archive was not streamed through the response"
        assert max(sizes) <= cap
        # The route is 32 MB; holding it (let alone twice) would show here.
        assert peak < 8 * 1024 * 1024, f"peak traced memory {peak} bytes"
        with tarfile.open(out, mode="r:gz") as tar:
            assert sorted(tar.getnames()) == [f"{LID}--0/qcamera.ts", f"{LID}--1/qcamera.ts"]
            for seg in (0, 1):
                assert tar.extractfile(f"{LID}--{seg}/qcamera.ts").read() == payload[seg]

    @pytest.mark.asyncio
    async def test_segment_filter_streams_only_requested(self, client, mock_store, tmp_path):
        for seg in (0, 1):
            (mock_store.data_dir / f"{LID}--{seg}" / "rlog.zst").write_bytes(b"rlog %d" % seg)
        c = await client
        resp = await c.get(f"/v1/route/{LID}/download?files=rlog&segments=1")
        assert resp.status == 200
        body = await resp.read()
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            assert tar.getnames() == [f"{LID}--1/rlog.zst"]
            assert tar.extractfile(f"{LID}--1/rlog.zst").read() == b"rlog 1"

    @pytest.mark.asyncio
    async def test_no_matching_files_is_404_json(self, client, mock_store):
        c = await client
        resp = await c.get(f"/v1/route/{LID}/download?files=ecamera")
        assert resp.status == 404
        assert "error" in json.loads(await resp.text())

    @pytest.mark.asyncio
    async def test_worker_stops_when_client_disconnects(self, client, mock_store, monkeypatch):
        for seg in (0, 1):
            (mock_store.data_dir / f"{LID}--{seg}" / "fcamera.hevc").write_bytes(os.urandom(16 * 1024 * 1024))
        monkeypatch.setattr(storage_management, "DOWNLOAD_CHUNK", 64 * 1024)

        done = threading.Event()
        outcome = {}
        orig = hr.write_download_tar

        def wrapped(*a, **k):
            try:
                orig(*a, **k)
                outcome["result"] = "completed"
            except BaseException as e:
                outcome["result"] = e
                raise
            finally:
                done.set()

        monkeypatch.setattr(hr, "write_download_tar", wrapped)
        c = await client
        resp = await c.get(f"/v1/route/{LID}/download?files=fcamera")
        assert resp.status == 200
        await resp.content.readexactly(64 * 1024)
        resp.close()

        loop = asyncio.get_running_loop()
        assert await loop.run_in_executor(None, done.wait, 5), "worker still running after disconnect"
        assert outcome["result"] != "completed"


# ─── Item 4: engagement compute churn ────────────────────────────────

class TestEngagementOnView:
    def _prime(self, store, **meta):
        store._metadata[LID].update({"engagement_metric_version": 2,
                                     "drive_bookmarks_imported": True, **meta})
        store._rebuild_routes()

    @pytest.mark.asyncio
    async def test_no_coords_does_not_rebuild_or_save(self, client, mock_store):
        self._prime(mock_store)
        _write_events(mock_store, LID, (0, 1))
        calls, patches = _counting(mock_store)
        c = await client
        with patches[0], patches[1], patches[2]:
            for _ in range(4):
                resp = await c.get(f"/v1/route/{LID}/")
                assert resp.status == 200
                assert (await resp.json())["events_cached"] is True
        assert calls["rebuild"] == 0
        assert calls["save"] == 0

    @pytest.mark.asyncio
    async def test_unchanged_value_does_not_rebuild_or_save(self, client, mock_store):
        # Coords exist but hold no GPS samples: the value stays None.
        self._prime(mock_store)
        _write_events(mock_store, LID, (0, 1))
        for seg in (0, 1):
            (mock_store.data_dir / f"{LID}--{seg}" / "coords.json").write_text("[]")
        calls, patches = _counting(mock_store)
        c = await client
        with patches[0], patches[1], patches[2]:
            for _ in range(4):
                assert (await c.get(f"/v1/route/{LID}/")).status == 200
        assert calls["rebuild"] == 0
        assert calls["save"] == 0
        assert mock_store._metadata[LID].get("engagement_pct") is None

    @pytest.mark.asyncio
    async def test_coords_appearing_later_get_computed(self, client, mock_store,
                                                       sample_events_json, sample_coords_json):
        self._prime(mock_store)
        _write_events(mock_store, LID, (0,), sample_events_json)
        _write_events(mock_store, LID, (1,))
        c = await client
        first = await (await c.get(f"/v1/route/{LID}/")).json()
        assert first["engagement_pct"] is None

        for seg in (0, 1):
            (mock_store.data_dir / f"{LID}--{seg}" / "coords.json").write_text(json.dumps(sample_coords_json))
        calls, patches = _counting(mock_store)
        with patches[0], patches[1], patches[2]:
            later = await (await c.get(f"/v1/route/{LID}/")).json()
            assert later["engagement_pct"] == 25  # 500 m engaged of 2000 m
            again = await (await c.get(f"/v1/route/{LID}/")).json()
            assert again["engagement_pct"] == 25
        assert calls["save"] == 1
        assert mock_store._metadata[LID]["engagement_pct"] == 25

    @pytest.mark.asyncio
    async def test_legacy_value_still_migrates_once(self, client, mock_store):
        mock_store._metadata[LID].update({"engagement_pct": 80, "drive_bookmarks_imported": True})
        mock_store._rebuild_routes()
        _write_events(mock_store, LID, (0, 1))
        calls, patches = _counting(mock_store)
        c = await client
        with patches[0], patches[1], patches[2]:
            for _ in range(3):
                assert (await c.get(f"/v1/route/{LID}/")).status == 200
        assert calls["save"] == 1
        assert mock_store._metadata[LID]["engagement_metric_version"] == 2
        assert mock_store._metadata[LID]["engagement_pct"] is None


# ─── Item 5: segment gaps ────────────────────────────────────────────

class TestSegmentGap:
    @pytest.mark.asyncio
    async def test_gap_route_reports_events_cached(self, client, mock_store):
        shutil.move(str(mock_store.data_dir / f"{LID}--1"), str(mock_store.data_dir / f"{LID}--2"))
        mock_store.scan(force=True)
        _write_events(mock_store, LID, (0, 2))
        c = await client
        data = await (await c.get(f"/v1/route/{LID}/")).json()
        assert data["maxqlog"] == 2
        assert data["events_cached"] is True
        assert mock_store._metadata[LID].get("drive_bookmarks_imported") is True

    @pytest.mark.asyncio
    async def test_missing_events_still_not_cached(self, client, mock_store):
        _write_events(mock_store, LID, (0,))
        c = await client
        data = await (await c.get(f"/v1/route/{LID}/")).json()
        assert data["events_cached"] is False


# ─── Item 6: routes without GPS time ─────────────────────────────────

class TestRoutesWithoutGpsTime:
    def _drop_gps_time(self, store):
        meta = store._metadata[LID]
        meta.pop("gps_time")
        meta["wall_time_nanos"] = 1731649800 * 10**9
        store._rebuild_routes()
        assert store.get_route(LID) is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tab", ["recent", "all"])
    async def test_listed_without_bounds(self, client, mock_store, tab):
        self._drop_gps_time(mock_store)
        c = await client
        data = await (await c.get(f"/v1/devices/test123/routes?filter={tab}&limit=10")).json()
        assert LID in [r["local_id"] for r in data]

    @pytest.mark.asyncio
    async def test_listed_in_saved_without_bounds(self, client, mock_store):
        self._drop_gps_time(mock_store)
        mock_store.preserve_route(LID)
        c = await client
        data = await (await c.get("/v1/devices/test123/routes?filter=saved&limit=10")).json()
        assert [r["local_id"] for r in data] == [LID]

    @pytest.mark.asyncio
    async def test_excluded_when_bounded(self, client, mock_store):
        self._drop_gps_time(mock_store)
        c = await client
        data = await (await c.get("/v1/devices/test123/routes?filter=all&limit=10"
                                  "&after_gps=1000&before_gps=9999999999")).json()
        ids = [r["local_id"] for r in data]
        assert LID not in ids
        assert "00000100--def456" in ids


# ─── Item 7: bad input ───────────────────────────────────────────────

async def _assert_400(resp):
    assert resp.status == 400, await resp.text()
    assert "error" in json.loads(await resp.text())


class TestBadInput:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", [
        "limit=x", "offset=x", "before_counter=x", "after_gps=x", "before_gps=x",
    ])
    async def test_route_list_params(self, client, query):
        c = await client
        await _assert_400(await c.get(f"/v1/devices/test123/routes?filter=all&{query}"))

    @pytest.mark.asyncio
    async def test_routes_segments_limit(self, client):
        c = await client
        await _assert_400(await c.get("/v1/devices/test123/routes_segments?limit=x"))

    @pytest.mark.asyncio
    async def test_bookmark_index(self, client):
        c = await client
        await _assert_400(await c.put(f"/v1/route/{LID}/bookmark/abc", json={"label": "x"}))
        await _assert_400(await c.delete(f"/v1/route/{LID}/bookmark/abc"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,path", [
        ("post", "note"), ("post", "bookmark"), ("put", "bookmark/0"),
    ])
    async def test_bad_json_body(self, client, method, path):
        c = await client
        req = getattr(c, method)
        await _assert_400(await req(f"/v1/route/{LID}/{path}", data=b"not json",
                                    headers={"Content-Type": "application/json"}))
        await _assert_400(await req(f"/v1/route/{LID}/{path}", json=[1]))

    @pytest.mark.asyncio
    async def test_bookmark_label_and_time(self, client):
        c = await client
        url = f"/v1/route/{LID}/bookmark"
        await _assert_400(await c.post(url, json={"label": None}))
        await _assert_400(await c.post(url, json={"label": 5}))
        await _assert_400(await c.put(f"{url}/0", json={"label": None}))
        await _assert_400(await c.post(url, json={"time_sec": "abc", "label": "x"}))
        await _assert_400(await c.post(url, json={"time_sec": None, "label": "x"}))
        await _assert_400(await c.post(url, json={"time_sec": "nan", "label": "x"}))

    @pytest.mark.asyncio
    async def test_connectdata_segment(self, client):
        c = await client
        await _assert_400(await c.get("/connectdata/test123/whatever/x/qcamera.ts"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", [
        f"/v1/dashboard/telemetry/{LID}/x",
        f"/v1/route/{LID}/signals/data/carState/x",
        f"/v1/route/{LID}/signals/all/1-x",
        f"/v1/route/{LID}/signals/catalog?segments=a",
    ])
    async def test_segment_spec(self, client, path):
        c = await client
        await _assert_400(await c.get(path))

    @pytest.mark.asyncio
    async def test_huge_segment_range_is_clamped(self, client, mock_store):
        seen = {}

        def fake_extract(pairs, *a):
            seen["pairs"] = pairs
            return []

        (mock_store.data_dir / f"{LID}--1" / "qlog.zst").write_bytes(b"q")
        c = await client
        with patch("handlers.dashboard.extract_dashboard_telemetry", fake_extract):
            resp = await c.get(f"/v1/dashboard/telemetry/{LID}/0-99999999999")
        assert resp.status == 200
        assert [s for s, _ in seen["pairs"]] == [0, 1]


class TestParseSegments:
    def test_clamps_before_building(self):
        from route_helpers import _parse_segments
        assert _parse_segments("0-99999999999", 3) == [0, 1, 2, 3]
        assert _parse_segments("2,9,1", 3) == [1, 2]
        assert _parse_segments("0-2,1-3", 3) == [0, 1, 2, 3]
        assert _parse_segments("5-2", 3) == []

    @pytest.mark.parametrize("spec", ["x", "1-x", "", "1,,2", "-3", "1.5"])
    def test_malformed_is_400(self, spec):
        from route_helpers import _parse_segments
        with pytest.raises(web.HTTPBadRequest):
            _parse_segments(spec, 3)
