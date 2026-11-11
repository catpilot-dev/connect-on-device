"""Off switch for reverse geocoding (route start/end addresses via Nominatim).

The switch is a COD-owned setting kept in the top-level ``settings`` object of
.route_metadata.json (not an openpilot param: Params::clearAll unlinks every
unregistered file in the params dir). It defaults to on. While it is off no
code path may reach nominatim.openstreetmap.org, and no retry stamp is left
behind, so turning it back on looks the addresses up straight away.
"""

import ast
import asyncio
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import route_store
from route_store import RouteStore

LID = "00000042--abc"
NOMINATIM_ROAD = {"address": {"road": "Main St", "city": "Shanghai"}}


def _store(path):
    with patch.object(RouteStore, "_detect_dongle_id"), \
         patch.object(RouteStore, "_detect_agnos_version"):
        s = RouteStore(str(path))
    s._dongle_id = "test123"
    return s


def _mk_route(path, lid, nseg, coords=False):
    for i in range(nseg):
        d = Path(path) / f"{lid}--{i}"
        d.mkdir()
        (d / "qlog.zst").write_bytes(b"")
        if coords:
            (d / "coords.json").write_text(json.dumps(
                [{"t": 0, "lat": 31.0, "lng": 121.0, "dist": 0}]))


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


@pytest.fixture
def nominatim(monkeypatch):
    """Stand-in for the network: records every urlopen() and answers with a
    road-level Nominatim result. The real _reverse_geocode runs on top of it,
    so a call counted here is a request that would have left the device."""
    calls = []

    def fake_urlopen(req, *a, **k):
        calls.append(getattr(req, "full_url", req))
        return _FakeResp(json.dumps(NOMINATIM_ROAD).encode())

    monkeypatch.setattr(route_store.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(route_store.time, "sleep", lambda s: None)  # rate limit
    return calls


def _geocodable_store(tmp_path, **meta):
    _mk_route(tmp_path, LID, 2, coords=True)
    (tmp_path / ".route_metadata.json").write_text(json.dumps(
        {"routes": {LID: {"gps_time": 1.7e9, "enriched": True, "dongle_id": "d",
                          "gps_coordinates": [31.0, 121.0], **meta}}}))
    s = _store(tmp_path)
    s.scan(force=True)
    return s


def _unparsed_store(tmp_path, monkeypatch):
    """A route on disk that no log parse has seen yet, with a GPS fix in seg 0."""
    _mk_route(tmp_path, LID, 2)
    s = _store(tmp_path)
    s.scan(force=True)
    monkeypatch.setattr(RouteStore, "_enrich_one", lambda self, lid, segs: {
        "start_lat": 31.0, "start_lng": 121.0, "gps_time": 1.7e9, "dongle_id": "d"})
    return s


# ─── Where the setting lives ─────────────────────────────────────────

class TestSettingStorage:
    def test_default_on_without_metadata_file(self, tmp_path):
        assert _store(tmp_path).reverse_geocode_enabled is True

    def test_default_on_for_old_file_without_settings(self, tmp_path):
        (tmp_path / ".route_metadata.json").write_text(json.dumps(
            {"hidden_routes": {}, "preserved_routes": [], "routes": {LID: {"notes": "n"}}}))
        assert _store(tmp_path).reverse_geocode_enabled is True

    @pytest.mark.parametrize("settings", ["junk", [], {"reverse_geocode": "no"}, None])
    def test_malformed_settings_mean_default_and_keep_routes(self, tmp_path, settings):
        (tmp_path / ".route_metadata.json").write_text(json.dumps(
            {"settings": settings, "routes": {LID: {"notes": "n"}}}))
        s = _store(tmp_path)
        assert s.reverse_geocode_enabled is True
        assert s._metadata[LID]["notes"] == "n"

    def test_off_persists_across_restart(self, tmp_path):
        (tmp_path / ".route_metadata.json").write_text(json.dumps(
            {"hidden_routes": {"h--1": 1.0}, "preserved_routes": ["p--1"],
             "routes": {LID: {"notes": "n"}}}))
        s = _store(tmp_path)
        assert s.set_reverse_geocode_enabled(False) is True
        on_disk = json.loads((tmp_path / ".route_metadata.json").read_text())
        assert on_disk["settings"] == {"reverse_geocode": False}
        assert on_disk["routes"][LID]["notes"] == "n"
        assert on_disk["hidden_routes"] == {"h--1": 1.0}
        assert on_disk["preserved_routes"] == ["p--1"]
        assert _store(tmp_path).reverse_geocode_enabled is False

    def test_back_on_persists(self, tmp_path):
        s = _store(tmp_path)
        s.set_reverse_geocode_enabled(False)
        s.set_reverse_geocode_enabled(True)
        assert _store(tmp_path).reverse_geocode_enabled is True

    def test_unrelated_saves_keep_the_setting(self, tmp_path):
        s = _geocodable_store(tmp_path)
        s.set_reverse_geocode_enabled(False)
        s.set_note(LID, "hello")
        assert json.loads(s._metadata_path.read_text())["settings"] == {"reverse_geocode": False}

    def test_failed_save_reports_and_keeps_old_value(self, tmp_path):
        s = _store(tmp_path)
        s._save_disabled = True
        assert s.set_reverse_geocode_enabled(False) is False
        assert s.reverse_geocode_enabled is True


# ─── No request to Nominatim while the switch is off ─────────────────

class TestNoRequestWhenOff:
    @pytest.mark.parametrize("enabled", [True, False])
    def test_lookup_choke_point(self, tmp_path, nominatim, enabled):
        s = _store(tmp_path)
        s.set_reverse_geocode_enabled(enabled)
        name, is_road = s._lookup_address(31.0, 121.0)
        assert len(nominatim) == (1 if enabled else 0)
        assert (name, is_road) == (("Main St", True) if enabled else (None, False))

    @pytest.mark.parametrize("enabled", [True, False])
    def test_geocode_route(self, tmp_path, nominatim, enabled):
        s = _geocodable_store(tmp_path)
        s.set_reverse_geocode_enabled(enabled)
        assert s.geocode_route(LID) is enabled
        assert bool(nominatim) is enabled
        meta = json.loads(s._metadata_path.read_text())["routes"][LID]
        assert ("geocode_attempted_at" in meta) is enabled
        assert (meta.get("start_address") == "Main St") is enabled

    @pytest.mark.parametrize("enabled", [True, False])
    def test_enrich_single_new(self, tmp_path, monkeypatch, nominatim, enabled):
        s = _unparsed_store(tmp_path, monkeypatch)
        s.set_reverse_geocode_enabled(enabled)
        assert s.enrich_single_new(LID) is not None
        assert bool(nominatim) is enabled
        assert (s._metadata[LID].get("start_address") == "Main St") is enabled
        assert "geocode_attempted_at" not in s._metadata[LID]

    @pytest.mark.parametrize("enabled", [True, False])
    def test_enrich_new_routes(self, tmp_path, monkeypatch, nominatim, enabled):
        s = _unparsed_store(tmp_path, monkeypatch)
        s.set_reverse_geocode_enabled(enabled)
        assert s.enrich_new_routes() == 1
        assert bool(nominatim) is enabled
        assert (s._metadata[LID].get("start_address") == "Main St") is enabled
        assert "geocode_attempted_at" not in s._metadata[LID]

    def test_turning_back_on_looks_up_at_once(self, tmp_path, nominatim):
        s = _geocodable_store(tmp_path)
        s.set_reverse_geocode_enabled(False)
        for _ in range(3):
            assert s.geocode_route(LID) is False
        assert not nominatim
        s.set_reverse_geocode_enabled(True)
        assert s.geocode_route(LID) is True
        assert s._metadata[LID]["start_address"] == "Main St"
        assert s._metadata[LID]["end_address"] == "Main St"

    def test_switched_off_mid_lookup_leaves_no_stamp(self, tmp_path, monkeypatch):
        s = _geocodable_store(tmp_path)
        calls = []

        def first_then_off(lat, lng):
            calls.append(1)
            s.set_reverse_geocode_enabled(False)
            return "Main St", True
        monkeypatch.setattr(route_store, "_reverse_geocode", first_then_off)
        s.geocode_route(LID)
        assert len(calls) == 1  # the end lookup was gated
        assert "geocode_attempted_at" not in s._metadata[LID]

    def test_stored_addresses_kept_and_shown(self, tmp_path, nominatim):
        s = _geocodable_store(tmp_path, start_address="Old Rd", end_address="New Rd")
        s.set_reverse_geocode_enabled(False)
        s._rebuild_routes()
        route = s.get_route(s._local_id_map[LID])
        assert (route["start_address"], route["end_address"]) == ("Old Rd", "New Rd")
        s.scan(force=True)
        assert s.get_route(s._local_id_map[LID])["start_address"] == "Old Rd"
        assert _store(tmp_path)._metadata[LID]["start_address"] == "Old Rd"
        assert not nominatim


class TestSingleChokePoint:
    """A future call site must not be able to reach Nominatim around the gate."""

    @staticmethod
    def _references(name):
        tree = ast.parse(Path(route_store.__file__).read_text())
        found = []

        def walk(node, scope):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    walk(child, scope + [child.name])
                    continue
                if (isinstance(child, ast.Name) and child.id == name
                        and isinstance(child.ctx, ast.Load)) or \
                   (isinstance(child, ast.Attribute) and child.attr == name):
                    found.append(".".join(scope))
                walk(child, scope)
        walk(tree, [])
        return set(found)

    def test_reverse_geocode_called_only_through_the_gate(self):
        assert self._references("_reverse_geocode") == {"RouteStore._lookup_address"}

    def test_urlopen_only_in_reverse_geocode(self):
        assert self._references("urlopen") == {"_reverse_geocode"}

    def test_nominatim_url_only_in_reverse_geocode(self):
        assert self._references("_NOMINATIM_URL") == {"_reverse_geocode"}


# ─── Toggles API ─────────────────────────────────────────────────────

class TestTogglesApi:
    @pytest.mark.asyncio
    async def test_get_reports_default_on(self, client):
        c = await client
        body = await (await c.get("/v1/toggles")).json()
        assert body["CodReverseGeocode"] is True

    @pytest.mark.asyncio
    async def test_post_off_writes_store_not_params(self, client, mock_store, isolate_params):
        c = await client
        resp = await c.post("/v1/toggles", json={"key": "CodReverseGeocode", "value": False})
        assert resp.status == 200
        assert (await resp.json())["value"] is False
        assert mock_store.reverse_geocode_enabled is False
        assert not (isolate_params / "CodReverseGeocode").exists()
        on_disk = json.loads(mock_store._metadata_path.read_text())
        assert on_disk["settings"] == {"reverse_geocode": False}
        body = await (await c.get("/v1/toggles")).json()
        assert body["CodReverseGeocode"] is False

    @pytest.mark.asyncio
    async def test_not_locked_onroad(self, client, mock_store, isolate_params):
        (isolate_params / "IsOffroad").write_text("0")
        c = await client
        resp = await c.post("/v1/toggles", json={"key": "CodReverseGeocode", "value": False})
        assert resp.status == 200
        assert mock_store.reverse_geocode_enabled is False

    @pytest.mark.asyncio
    async def test_failed_save_is_an_error(self, client, mock_store):
        mock_store._save_disabled = True
        c = await client
        resp = await c.post("/v1/toggles", json={"key": "CodReverseGeocode", "value": False})
        assert resp.status == 500
        assert mock_store.reverse_geocode_enabled is True


# ─── Background trigger on route view ────────────────────────────────

class TestRouteViewTrigger:
    LID = "00000042--abc123"  # conftest mock_store: GPS, no addresses

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enabled", [True, False])
    async def test_route_view_submits_geocode_only_when_on(self, client, mock_store,
                                                           monkeypatch, enabled):
        meta = mock_store._metadata[self.LID]
        meta.update({"engagement_metric_version": 2, "drive_bookmarks_imported": True})
        for seg in (0, 1):
            (mock_store.data_dir / f"{self.LID}--{seg}" / "events.json").write_text("[]")
        mock_store._rebuild_routes()
        mock_store.set_reverse_geocode_enabled(enabled)

        ran = []

        def geocode(lid):
            ran.append(lid)
            return False
        monkeypatch.setattr(mock_store, "geocode_route", geocode)

        loop = asyncio.get_running_loop()
        submitted = []
        orig = loop.run_in_executor

        def recording(executor, func, *args):
            submitted.append(func)
            return orig(executor, func, *args)
        monkeypatch.setattr(loop, "run_in_executor", recording)

        c = await client
        resp = await c.get(f"/v1/route/{self.LID}/")
        assert resp.status == 200
        await asyncio.sleep(0.05)
        assert (geocode in submitted) is enabled
        assert bool(ran) is enabled
