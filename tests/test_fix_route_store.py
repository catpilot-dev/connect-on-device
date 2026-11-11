"""Regression tests for route-store defects: metadata persistence, enrichment
of drive-stats-first routes, preserved fields, bookmarks, geocoding,
param writes and lookups."""

import json
import os
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import route_store
from route_store import RouteStore

STATS = {"distance_m": 30_000, "duration_s": 1500, "engaged_m": 0, "engaged_s": 0}


def _store(path):
    with patch.object(RouteStore, "_detect_dongle_id"), \
         patch.object(RouteStore, "_detect_agnos_version"):
        s = RouteStore(str(path))
    s._dongle_id = "test123"
    return s


def _mk_route(path, lid, nseg):
    for i in range(nseg):
        d = Path(path) / f"{lid}--{i}"
        d.mkdir()
        (d / "qlog.zst").write_bytes(b"")


@pytest.fixture
def no_geocode(monkeypatch):
    monkeypatch.setattr(route_store, "_reverse_geocode", lambda lat, lng: ("Main St", True))


# ─── item 0: onroad detection ─────────────────────────────────────────

class TestIsOnroad:
    @pytest.fixture
    def params(self, isolate_params, monkeypatch):
        monkeypatch.setattr(route_store, "PARAMS_DIR", str(isolate_params))
        return isolate_params

    def test_is_offroad_zero_means_onroad(self, params):
        (params / "IsOffroad").write_text("0")
        assert RouteStore._is_onroad() is True

    def test_is_offroad_one_wins_over_stale_is_onroad(self, params):
        (params / "IsOffroad").write_text("1")
        (params / "IsOnroad").write_text("1")
        assert RouteStore._is_onroad() is False

    def test_legacy_is_onroad_when_is_offroad_missing(self, params):
        (params / "IsOnroad").write_text("1")
        assert RouteStore._is_onroad() is True

    def test_empty_is_offroad_falls_back_to_legacy(self, params):
        (params / "IsOffroad").write_text("")
        (params / "IsOnroad").write_text("1")
        assert RouteStore._is_onroad() is True

    def test_both_missing_is_offroad(self, params):
        assert RouteStore._is_onroad() is False


# ─── item 1: concurrent saves ─────────────────────────────────────────

class TestConcurrentSave:
    def test_overlapping_saves_never_corrupt_file(self, tmp_path):
        s = _store(tmp_path)
        s._metadata = {f"{i:08x}--x": {"notes": "n" * 500} for i in range(800)}
        bad = 0
        for trial in range(40):
            def b():
                s._metadata["00000000--x"]["notes"] = "short" if trial % 2 else "n" * 500
                s._save_metadata()
            ts = [threading.Thread(target=s._save_metadata), threading.Thread(target=b)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            try:
                json.loads(s._metadata_path.read_text())
            except ValueError:
                bad += 1
        assert bad == 0
        leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []

    def test_save_retries_snapshot_changed_during_iteration(self, tmp_path):
        s = _store(tmp_path)
        s._metadata = {"a--b": {"notes": "x"}}
        real_dumps = json.dumps
        calls = []

        def flaky(obj, *a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("dictionary changed size during iteration")
            return real_dumps(obj, *a, **kw)
        with patch("route_store.json.dumps", side_effect=flaky):
            s._save_metadata()
        assert len(calls) == 2
        assert json.loads(s._metadata_path.read_text())["routes"]["a--b"]["notes"] == "x"

    def test_save_failure_logged_at_warning(self, tmp_path, caplog):
        s = _store(tmp_path)
        s._metadata = {"a--b": {"notes": "x"}}
        with patch("route_store.os.replace", side_effect=OSError("disk full")), \
             caplog.at_level("WARNING", logger="connect"):
            s._save_metadata()
        assert any(r.levelname == "WARNING" and "disk full" in r.getMessage()
                   for r in caplog.records)


# ─── item 2: unreadable metadata ──────────────────────────────────────

class TestUnreadableMetadata:
    def test_corrupt_file_is_moved_aside_not_overwritten(self, tmp_path, caplog):
        good = {"hidden_routes": {"a--1": 1.0}, "preserved_routes": ["b--2"],
                "routes": {"b--2": {"notes": "keep me"}}}
        txt = json.dumps(good, indent=2)[:-5]
        (tmp_path / ".route_metadata.json").write_text(txt)
        with caplog.at_level("ERROR", logger="connect"):
            s = _store(tmp_path)
        assert any(r.levelname == "ERROR" for r in caplog.records)
        s.set_note("c--3", "new")
        aside = [p for p in tmp_path.iterdir()
                 if p.name.startswith(".route_metadata.json.") and p.name != ".route_metadata.json"]
        assert len(aside) == 1
        assert aside[0].read_text() == txt
        assert json.loads((tmp_path / ".route_metadata.json").read_text())["routes"]["c--3"]["notes"] == "new"


# ─── item 3: drive-stats-first routes ─────────────────────────────────

class TestDriveStatsFirstRoute:
    def test_still_pending_and_enriched_by_list_path(self, tmp_path, monkeypatch, no_geocode):
        lid = "00000010--aaaa"
        _mk_route(tmp_path, lid, 3)
        s = _store(tmp_path)
        s.scan(force=True)
        s.set_drive_stats(lid, STATS, gps_time=1_750_000_000.0)
        assert lid in {p["local_id"] for p in s.get_pending_route_ids()}
        calls = []
        monkeypatch.setattr(route_store, "_parse_log_metadata", lambda p: (calls.append(p), {
            "start_lat": 31.2, "start_lng": 121.5, "gps_time": 1_750_000_010.0,
            "dongle_id": "d", "car_fingerprint": "BMW", "version": "0.11.2"})[1])
        assert s.enrich_new_routes() == 1
        assert calls
        meta = s._metadata[lid]
        assert meta["car_fingerprint"] == "BMW"
        assert meta["drive_stats"]["distance_m"] == 30_000
        assert meta["start_address"] == "Main St"
        assert lid not in {p["local_id"] for p in s.get_pending_route_ids()}

    def test_scan_endpoint_path_accepts_it(self, tmp_path, monkeypatch, no_geocode):
        lid = "00000010--aaaa"
        _mk_route(tmp_path, lid, 3)
        s = _store(tmp_path)
        s.scan(force=True)
        s.set_drive_stats(lid, STATS, gps_time=1_750_000_000.0)
        monkeypatch.setattr(route_store, "_parse_log_metadata", lambda p: {
            "start_lat": 31.2, "start_lng": 121.5, "gps_time": 1_750_000_010.0, "dongle_id": "d"})
        route = s.enrich_single_new(lid)
        assert route is not None
        assert route["start_lng"] == 121.5
        assert s._metadata[lid]["drive_stats"]["distance_m"] == 30_000

    def test_listed_only_under_its_final_name(self, tmp_path, monkeypatch, no_geocode):
        lid = "00000010--aaaa"
        _mk_route(tmp_path, lid, 3)
        s = _store(tmp_path)
        s.scan(force=True)
        s.set_drive_stats(lid, STATS, gps_time=1_750_000_000.0)
        # A UTC-dated provisional fullname would orphan caches keyed by it.
        assert lid not in s._local_id_map
        monkeypatch.setattr(route_store, "_parse_log_metadata", lambda p: {
            "start_lat": 31.2, "start_lng": 121.5, "gps_time": 1_750_000_000.0, "dongle_id": "d"})
        s.enrich_new_routes()
        assert s._local_id_map[lid] == "d/2025-06-15--23-06-40"

    def test_still_counts_in_drive_stats_aggregate(self, tmp_path):
        lid = "00000010--aaaa"
        _mk_route(tmp_path, lid, 3)
        s = _store(tmp_path)
        s.scan(force=True)
        s.set_drive_stats(lid, STATS, gps_time=1_750_000_000.0)
        assert s._stats["all"]["routes"] == 1
        assert s._stats["all"]["distance_m"] == 30_000

    def test_no_fix_drive_not_invalid_and_not_reclaimed_first(self, tmp_path):
        old, new = "00000001--old0000000", "00000050--new0000000"
        _mk_route(tmp_path, old, 3)
        _mk_route(tmp_path, new, 3)
        (tmp_path / ".route_metadata.json").write_text(json.dumps(
            {"routes": {old: {"gps_time": 1.6e9, "enriched": True}}}))
        s = _store(tmp_path)
        s.scan(force=True)
        s.set_drive_stats(new, STATS, gps_time=None)
        assert new in {p["local_id"] for p in s.get_pending_route_ids()}
        assert new not in {r["_local_id"] for r in s.get_recycled_routes()}

        import storage_management as sm
        def fake_free(store):  # low until the first route is reclaimed
            both = (tmp_path / f"{old}--0").exists() and (tmp_path / f"{new}--0").exists()
            return 15 * 2**30 if both else 25 * 2**30
        with patch.object(sm, "_free_bytes", fake_free), \
             patch.object(sm, "cleanup_thresholds", lambda store: (20 * 2**30, 10 * 2**30)), \
             patch.object(sm, "_cleanup_screenshots"), patch.object(sm, "_cleanup_hud_cache"), \
             patch.object(sm, "_cleanup_media_cache"), patch.object(sm, "_cleanup_json_cache"), \
             patch("config.COD_CACHE_DIR", str(tmp_path / "nocache")):
            res = sm.run_cleanup(s)
        assert [d["route"] for d in res["deleted"]] == [old]
        assert (tmp_path / f"{new}--0").exists()

    def test_note_on_unscanned_route_keeps_it_pending(self, tmp_path):
        lid = "00000010--aaaa"
        _mk_route(tmp_path, lid, 2)
        s = _store(tmp_path)
        s.scan(force=True)
        s.set_note(lid, "hello")
        assert lid in {p["local_id"] for p in s.get_pending_route_ids()}
        assert lid not in {r["_local_id"] for r in s.get_recycled_routes()}


# ─── item 4: preserved derived fields ─────────────────────────────────

class TestReenrichKeepsDerivedFields:
    def test_open_keeps_address_engagement_and_stops_repicking(self, tmp_path, monkeypatch, no_geocode):
        lid = "00000012--cccc"
        _mk_route(tmp_path, lid, 3)
        s = _store(tmp_path)
        s.scan(force=True)
        monkeypatch.setattr(route_store, "_parse_log_metadata", lambda p: {
            "start_lat": 31.2, "start_lng": 121.5, "dongle_id": "d",
            "wall_time_nanos": 1_700_000_000 * 10**9})
        monkeypatch.setattr(route_store, "_find_first_gps_time", lambda p: None)
        monkeypatch.setattr(route_store, "_find_first_gps", lambda p: (31.2, 121.5))
        monkeypatch.setattr(RouteStore, "_is_onroad", staticmethod(lambda: False))
        s.enrich_new_routes()
        m = s._metadata[lid]
        m["engagement_pct"] = 55
        m["engagement_metric_version"] = 2
        m["end_address"] = "X Rd"

        assert s.ensure_enriched(lid) is True
        m = s._metadata[lid]
        assert m["start_address"] == "Main St"
        assert m["end_address"] == "X Rd"
        assert m["engagement_pct"] == 55
        assert m["engagement_metric_version"] == 2
        assert m["gps_enrich_attempted"] is True

        assert s.enrich_new_routes() == 0
        assert s._metadata[lid]["enriched"] is True
        assert s.ensure_enriched(lid) is False

    def test_ensure_enriched_stamps_attempt_for_no_fix_route(self, tmp_path, monkeypatch):
        lid = "00000012--cccc"
        _mk_route(tmp_path, lid, 2)
        s = _store(tmp_path)
        s.scan(force=True)
        monkeypatch.setattr(RouteStore, "_is_onroad", staticmethod(lambda: False))
        monkeypatch.setattr(RouteStore, "_enrich_one", lambda self, lid, segs: {
            "start_lat": 1.0, "start_lng": 2.0, "dongle_id": "d"})
        assert s.ensure_enriched(lid) is True
        assert s._metadata[lid]["gps_enrich_attempted"] is True
        assert s.ensure_enriched(lid) is False


# ─── item 5: single-segment drives ────────────────────────────────────

class TestSingleSegmentDistance:
    @pytest.mark.parametrize("path", ["list", "scan"])
    def test_seg0_distance_kept(self, tmp_path, monkeypatch, no_geocode, path):
        lid = "00000011--bbbb"
        _mk_route(tmp_path, lid, 1)
        monkeypatch.setattr(route_store, "_parse_log_metadata", lambda p: {
            "start_lat": 31.2, "start_lng": 121.5, "gps_time": 1_750_000_000.0,
            "dongle_id": "d", "segment_distance_m": 450.0})
        s = _store(tmp_path)
        s.scan(force=True)
        if path == "list":
            s.enrich_new_routes()
        else:
            assert s.enrich_single_new(lid) is not None
        assert s._metadata[lid]["total_distance_m"] == 450.0
        assert lid in s._local_id_map
        assert lid not in {r["_local_id"] for r in s.get_recycled_routes()}


# ─── item 6: bookmarks ────────────────────────────────────────────────

class TestBookmarksRefreshRoute:
    def _store_with_route(self, tmp_path):
        lid = "00000042--abc"
        _mk_route(tmp_path, lid, 2)
        (tmp_path / ".route_metadata.json").write_text(json.dumps(
            {"routes": {lid: {"gps_time": 1.7e9, "enriched": True, "dongle_id": "d"}}}))
        s = _store(tmp_path)
        s.scan(force=True)
        return s, lid

    def test_add_update_delete_visible_in_route(self, tmp_path):
        s, lid = self._store_with_route(tmp_path)
        s.add_bookmark(lid, 12.0, "first")
        assert [b["label"] for b in s.get_route(lid)["bookmarks"]] == ["first"]
        s.add_bookmark(lid, 20.0, "second")
        s.update_bookmark(lid, 1, "renamed")
        assert [b["label"] for b in s.get_route(lid)["bookmarks"]] == ["first", "renamed"]
        s.delete_bookmark(lid, 0)
        s.delete_bookmark(lid, 0)
        assert not s.get_route(lid)["bookmarks"]

    def test_saved_without_media_executor(self, tmp_path):
        s, lid = self._store_with_route(tmp_path)
        gate = threading.Event()
        s._executor.submit(gate.wait)  # long media job occupying the worker
        try:
            s.add_bookmark(lid, 5.0, "x")
            on_disk = json.loads(s._metadata_path.read_text())
            assert on_disk["routes"][lid]["bookmarks"][0]["label"] == "x"
        finally:
            gate.set()


# ─── item 7: geocoding ────────────────────────────────────────────────

class TestGeocodeGuard:
    def _store_with_coords(self, tmp_path):
        lid = "00000042--abc"
        _mk_route(tmp_path, lid, 2)
        for i in range(2):
            (tmp_path / f"{lid}--{i}" / "coords.json").write_text(json.dumps(
                [{"t": 0, "lat": 31.0, "lng": 121.0, "dist": 0}]))
        (tmp_path / ".route_metadata.json").write_text(json.dumps(
            {"routes": {lid: {"gps_time": 1.7e9, "enriched": True, "dongle_id": "d",
                              "gps_coordinates": [31.0, 121.0]}}}))
        s = _store(tmp_path)
        s.scan(force=True)
        return s, lid

    def test_unsuccessful_attempt_not_repeated_on_every_view(self, tmp_path, monkeypatch):
        s, lid = self._store_with_coords(tmp_path)
        calls = []
        monkeypatch.setattr(route_store, "_reverse_geocode",
                            lambda lat, lng: (calls.append(1), ("Shanghai", False))[1])
        assert s.geocode_route(lid) is False
        n = len(calls)
        assert n > 0
        assert s.geocode_route(lid) is False
        assert len(calls) == n
        assert "geocode_attempted_at" in json.loads(s._metadata_path.read_text())["routes"][lid]

    def test_retry_after_interval(self, tmp_path, monkeypatch):
        s, lid = self._store_with_coords(tmp_path)
        monkeypatch.setattr(route_store, "_reverse_geocode", lambda lat, lng: (None, False))
        s.geocode_route(lid)
        s._metadata[lid]["geocode_attempted_at"] -= route_store.GEOCODE_RETRY_SEC + 1
        monkeypatch.setattr(route_store, "_reverse_geocode", lambda lat, lng: ("Main St", True))
        assert s.geocode_route(lid) is True
        assert s._metadata[lid]["start_address"] == "Main St"

    def test_second_call_while_running_returns_immediately(self, tmp_path, monkeypatch):
        s, lid = self._store_with_coords(tmp_path)
        started, release = threading.Event(), threading.Event()
        calls = []

        def slow(lat, lng):
            calls.append(1)
            started.set()
            release.wait(5)
            return None, False
        monkeypatch.setattr(route_store, "_reverse_geocode", slow)
        t = threading.Thread(target=s.geocode_route, args=(lid,))
        t.start()
        assert started.wait(5)
        n = len(calls)
        assert s.geocode_route(lid) is False
        assert len(calls) == n
        release.set()
        t.join()


# ─── item 8: atomic param writes ──────────────────────────────────────

class TestAtomicParamWrite:
    def test_write_param_replaces_atomically(self, isolate_params):
        import handler_helpers
        (isolate_params / "Key").write_text("old")
        seen = []
        real_replace = os.replace

        def spy(src, dst):
            seen.append((Path(src).parent, (isolate_params / "Key").read_text()))
            real_replace(src, dst)
        with patch("handler_helpers.os.replace", side_effect=spy), \
             patch("handler_helpers.os.fsync") as fsync:
            handler_helpers.write_param("Key", "new")
        assert seen == [(isolate_params, "old")]
        assert fsync.called
        assert (isolate_params / "Key").read_text() == "new"
        assert sorted(p.name for p in isolate_params.iterdir()) == ["Key"]

    def test_write_plugin_param_replaces_atomically(self, tmp_path, monkeypatch):
        import handler_helpers
        monkeypatch.setattr(handler_helpers, "PLUGINS_RUNTIME_DIR", str(tmp_path))
        data = tmp_path / "p" / "data"
        data.mkdir(parents=True)
        (data / "K").write_text("old")
        seen = []
        real_replace = os.replace

        def spy(src, dst):
            seen.append((data / "K").read_text())
            real_replace(src, dst)
        with patch("handler_helpers.os.replace", side_effect=spy):
            handler_helpers.write_plugin_param("p", "K", 7)
        assert seen == ["old"]
        assert (data / "K").read_text() == "7"


# ─── item 10: lookups ─────────────────────────────────────────────────

class TestLookupWithoutRescan:
    def test_hit_answers_from_index_after_ttl(self, mock_store, monkeypatch):
        monkeypatch.setattr(RouteStore, "_is_onroad", staticmethod(lambda: False))
        mock_store._last_scan -= route_store.CACHE_TTL + 1
        fullname = next(iter(mock_store._routes))
        scan_threads = []
        real_scan = mock_store.scan

        def spy(*a, **kw):
            scan_threads.append(threading.current_thread())
            return real_scan(*a, **kw)
        with patch.object(mock_store, "scan", side_effect=spy):
            assert mock_store.get_route(fullname)["fullname"] == fullname
            assert mock_store.get_route("00000042--abc123") is not None
            assert mock_store.get_local_id(fullname) == mock_store._fullname_map[fullname]
            assert mock_store.get_local_id("00000042--abc123") == "00000042--abc123"
            for t in threading.enumerate():
                if t is not threading.current_thread() and t.daemon:
                    t.join(5)
        assert threading.current_thread() not in scan_threads
        assert len(scan_threads) == 1  # one stale-index refresh, in the background
        assert mock_store._bg_scanning is False

    def test_miss_falls_back_to_scan(self, mock_store):
        lid = "00000300--brandnew"
        _mk_route(mock_store.data_dir, lid, 2)
        mock_store._metadata[lid] = {"route_id": lid, "dongle_id": "d", "gps_time": 1.75e9,
                                     "creation_time": None}
        mock_store._last_scan -= route_store.CACHE_TTL + 1
        assert mock_store.get_route(lid) is not None
        assert mock_store.get_local_id(lid) == lid


# ─── item 11: log iterator ────────────────────────────────────────────

class TestIterLog:
    @pytest.fixture
    def fake_cereal(self, monkeypatch):
        import types
        log_mod = types.SimpleNamespace(
            Event=types.SimpleNamespace(read_multiple_bytes=lambda data: [data]))
        cereal = types.ModuleType("openpilot.cereal")
        cereal.log = log_mod
        op = types.ModuleType("openpilot")
        op.cereal = cereal
        monkeypatch.setitem(sys.modules, "openpilot", op)
        monkeypatch.setitem(sys.modules, "openpilot.cereal", cereal)
        monkeypatch.setitem(sys.modules, "zstandard", types.ModuleType("zstandard"))

    def test_plain_log_file_is_closed(self, tmp_path, fake_cereal):
        import gc
        import warnings
        import log_parser
        p = tmp_path / "rlog"
        p.write_bytes(b"abc")
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            assert list(log_parser._iter_log(str(p))) == [b"abc"]
            gc.collect()
        assert not [x for x in w if issubclass(x.category, ResourceWarning)]
