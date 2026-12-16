"""Onroad guard: which params mean "driving", and which requests are refused then."""

import re

import pytest
from aiohttp import web
from yarl import URL

from handlers.middleware import is_onroad

ROUTE = "000003e5--c904a8df49"
ENCODED_ROUTE = "dongle%2F2024-11-15--13-50-00"   # decodes to a fullname with a slash


def _set(params_dir, **values):
    for key, value in values.items():
        (params_dir / key).write_text(value)


@pytest.fixture
def onroad(isolate_params):
    """The device as catpilot v0.11.2 leaves it while driving."""
    _set(isolate_params, IsOffroad="0")
    return isolate_params


@web.middleware
async def _stub_handler_middleware(request, handler):
    """Stand-in for every handler: requests that get past the guard do nothing."""
    resource = request.match_info.route.resource
    return web.json_response({"reached": resource.canonical if resource else None})


@pytest.fixture
def stub_client(aiohttp_client, app):
    app.middlewares.append(_stub_handler_middleware)
    return aiohttp_client(app)


async def _send(c, method, path):
    return await c.request(method, URL(path, encoded=True), json={})


# ─── Item 0: IsOffroad is the param catpilot v0.11.2 writes ──────────

ONROAD_PARAM_CASES = [
    ({"IsOffroad": "0"}, True),
    ({"IsOffroad": "1", "IsOnroad": "1"}, False),   # stale legacy file
    ({"IsOnroad": "1"}, True),                      # older base: legacy rule
    ({"IsOffroad": "", "IsOnroad": "1"}, True),     # empty counts as missing
    ({}, False),
]


@pytest.mark.parametrize("values,expected", ONROAD_PARAM_CASES)
def test_is_onroad_prefers_isoffroad(isolate_params, values, expected):
    _set(isolate_params, **values)
    assert is_onroad() is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("values,expected", ONROAD_PARAM_CASES)
async def test_device_is_onroad_endpoint_follows_same_rule(client, isolate_params, values, expected):
    _set(isolate_params, **values)
    c = await client
    resp = await c.get("/v1/device/isOnroad")
    assert resp.status == 200
    assert await resp.json() == {"isOnroad": expected}


@pytest.mark.asyncio
async def test_guard_fires_on_isoffroad_zero(stub_client, onroad):
    c = await stub_client
    resp = await c.post("/v1/device/reboot")
    assert resp.status == 409


# ─── Item 1: an encoded slash in the route name must not dodge the guard ─

@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [
    ("GET", f"/v1/route/{ENCODED_ROUTE}/hud_data"),
    ("POST", f"/v1/route/{ENCODED_ROUTE}/hud/prerender"),
    ("POST", f"/v1/route/{ENCODED_ROUTE}/clips"),
    ("GET", f"/v1/route/{ENCODED_ROUTE}/camera/fcamera/0"),
])
async def test_encoded_slash_route_name_still_refused(stub_client, onroad, method, path):
    c = await stub_client
    resp = await _send(c, method, path)
    assert resp.status == 409, await resp.text()


# ─── Items 2 and 3: endpoints the guard used to miss ─────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [
    ("POST", f"/v1/route/{ROUTE}/screenshot"),
    ("POST", f"/v1/route/{ROUTE}/scan"),
    ("POST", "/v1/osm/tiles/download"),
    ("DELETE", "/v1/osm/tiles/31/121"),
    ("GET", f"/v1/dashboard/telemetry/{ROUTE}/0,1"),
])
async def test_previously_unguarded_refused_onroad(stub_client, onroad, method, path):
    c = await stub_client
    resp = await _send(c, method, path)
    assert resp.status == 409, await resp.text()


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/osm/tiles/cancel"),
    ("GET", "/v1/osm/tiles"),
    ("GET", "/v1/osm/tiles/progress"),
])
async def test_osm_tiles_cancel_and_status_stay_open_onroad(stub_client, onroad, method, path):
    c = await stub_client
    resp = await _send(c, method, path)
    assert resp.status == 200


# ─── Item 4: offroad-only toggles ────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("key", [
    "AdbEnabled", "JoystickDebugMode", "LongitudinalManeuverMode",
    "AlphaLongitudinalEnabled", "OpenpilotEnabledToggle",
    "RecordFront", "RecordAudio",
])
async def test_locked_toggle_refused_onroad(client, onroad, key):
    _set(onroad, **{key: "0"})
    c = await client
    resp = await c.post("/v1/toggles", json={"key": key, "value": True})
    assert resp.status == 409
    assert (await resp.json())["isOnroad"] is True
    assert (onroad / key).read_text() == "0"


@pytest.mark.asyncio
async def test_locked_toggle_writable_offroad(client, isolate_params):
    _set(isolate_params, IsOffroad="1")
    c = await client
    resp = await c.post("/v1/toggles", json={"key": "JoystickDebugMode", "value": True})
    assert resp.status == 200
    assert (isolate_params / "JoystickDebugMode").read_text() == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("key,value,stored", [
    ("IsMetric", True, "1"),
    ("LongitudinalPersonality", 1, "1"),
    ("DisengageOnAccelerator", True, "1"),
])
async def test_unlocked_toggle_writable_onroad(client, onroad, key, value, stored):
    c = await client
    resp = await c.post("/v1/toggles", json={"key": key, "value": value})
    assert resp.status == 200
    assert (onroad / key).read_text() == stored


@pytest.mark.asyncio
async def test_mutex_write_cannot_flip_locked_partner(client, onroad, monkeypatch):
    import handlers.params as params
    monkeypatch.setitem(params._TOGGLE_MUTEX, "IsMetric", "JoystickDebugMode")
    _set(onroad, JoystickDebugMode="1")
    c = await client
    resp = await c.post("/v1/toggles", json={"key": "IsMetric", "value": True})
    assert resp.status == 409
    assert (onroad / "JoystickDebugMode").read_text() == "1"


def test_locked_set_is_a_subset_of_toggle_params():
    from handlers.params import ONROAD_LOCKED_TOGGLES, TOGGLE_PARAMS
    assert ONROAD_LOCKED_TOGGLES <= set(TOGGLE_PARAMS)


# ─── Item 5: CORS methods match the route table ──────────────────────

@pytest.mark.asyncio
async def test_cors_preflight_allows_put_for_bookmark_edit(client):
    c = await client
    resp = await c.options(f"/v1/route/{ROUTE}/bookmark/0",
                           headers={"Origin": "http://example", "Access-Control-Request-Method": "PUT"})
    allowed = {m.strip() for m in resp.headers["Access-Control-Allow-Methods"].split(",")}
    assert "PUT" in allowed


@pytest.mark.asyncio
async def test_cors_methods_equal_route_table_methods(client, app):
    c = await client
    resp = await c.options("/v1/toggles")
    allowed = {m.strip() for m in resp.headers["Access-Control-Allow-Methods"].split(",")}
    used = {r.method for r in app.router.routes()} - {"HEAD"}
    assert allowed == used | {"OPTIONS"}


# ─── Item 6: /v1/params input validation ─────────────────────────────

@pytest.mark.asyncio
async def test_params_set_bad_json_is_400(client):
    c = await client
    resp = await c.post("/v1/params", data="{not json", headers={"Content-Type": "application/json"})
    assert resp.status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["fast", None, [1]])
async def test_params_set_non_integer_value_is_400(client, value):
    c = await client
    resp = await c.post("/v1/params", json={"key": "LongitudinalPersonality", "value": value})
    assert resp.status == 400


@pytest.mark.asyncio
async def test_params_set_valid_value_still_written(client, isolate_params):
    c = await client
    resp = await c.post("/v1/params", json={"key": "LongitudinalPersonality", "value": 1})
    assert resp.status == 200
    assert (isolate_params / "LongitudinalPersonality").read_text() == "1"


# ─── Every registered route has a decided onroad behaviour ───────────

BLOCK, ALLOW = True, False

# (method, canonical path) -> refused while onroad. HEAD follows GET.
ONROAD_TABLE = {
    ("GET", "/v1/me/"): ALLOW,
    ("POST", "/v2/auth/"): ALLOW,
    ("GET", "/v1/me/devices/"): ALLOW,
    ("GET", "/v1.1/devices/{dongleId}/"): ALLOW,
    ("GET", "/v1.1/devices/{dongleId}/stats"): ALLOW,
    ("GET", "/v1/devices/{dongleId}/location"): ALLOW,
    ("GET", "/v1/devices/{dongleId}/routes/preserved"): ALLOW,
    ("GET", "/v1/devices/{dongleId}/routes"): ALLOW,
    ("GET", "/v1/devices/{dongleId}/routes_segments"): ALLOW,
    ("GET", "/v1/route/{routeName}/"): ALLOW,
    ("DELETE", "/v1/route/{routeName}/"): ALLOW,
    ("GET", "/v1/route/{routeName}/files"): ALLOW,
    ("GET", "/v1/route/{routeName}/manifest.m3u8"): ALLOW,
    ("GET", "/v1/route/{routeName}/share_signature"): ALLOW,
    ("POST", "/v1/route/{routeName}/note"): ALLOW,
    ("POST", "/v1/route/{routeName}/drive_stats"): ALLOW,
    ("POST", "/v1/route/{routeName}/bookmark"): ALLOW,
    ("PUT", "/v1/route/{routeName}/bookmark/{index}"): ALLOW,
    ("DELETE", "/v1/route/{routeName}/bookmark/{index}"): ALLOW,
    ("POST", "/v1/route/{routeName}/preserve"): ALLOW,
    ("DELETE", "/v1/route/{routeName}/preserve"): ALLOW,
    ("GET", "/v1/route/{routeName}/download"): BLOCK,
    ("POST", "/v1/route/{routeName}/enrich"): ALLOW,   # store.ensure_enriched skips onroad itself
    ("POST", "/v1/route/{routeName}/scan"): BLOCK,
    ("POST", "/v1/route/{routeName}/screenshot"): BLOCK,
    ("GET", "/v1/route/{routeName}/frame"): BLOCK,
    ("GET", "/v1/route/{routeName}/camera/{camera_type}/{segment}"): BLOCK,
    ("GET", "/v1/route/{routeName}/frame_times/{segment}"): BLOCK,
    ("GET", "/v1/route/{routeName}/mjpeg"): BLOCK,
    ("GET", "/v1/route/{routeName}/qcamera.m3u8"): BLOCK,
    ("GET", "/v1/route/{routeName}/qcamera_hls/{filename}"): BLOCK,
    ("GET", "/v1/route/{routeName}/hud_data"): BLOCK,
    ("GET", "/v1/hud/emblem/{brand}"): ALLOW,
    ("POST", "/v1/route/{routeName}/hud/prerender"): BLOCK,
    ("POST", "/v1/route/{routeName}/hud/cancel"): ALLOW,
    ("GET", "/v1/route/{routeName}/hud/progress"): ALLOW,
    ("GET", "/v1/route/{routeName}/hud/preview"): ALLOW,
    ("GET", "/v1/route/{routeName}/hud/video"): BLOCK,
    ("GET", "/v1/devices/{dongleId}/"): ALLOW,
    ("GET", "/v1/storage"): ALLOW,
    ("GET", "/health"): ALLOW,
    ("GET", "/v1/params"): ALLOW,
    ("POST", "/v1/params"): ALLOW,
    ("GET", "/v1/lateral-delay"): ALLOW,
    ("GET", "/v1/device"): ALLOW,
    ("GET", "/v1/device/isOnroad"): ALLOW,
    ("POST", "/v1/device/reboot"): BLOCK,
    ("POST", "/v1/device/poweroff"): BLOCK,
    ("POST", "/v1/device/language"): BLOCK,
    ("GET", "/v1/toggles"): ALLOW,
    ("POST", "/v1/toggles"): ALLOW,   # per-key lock in the handler
    ("GET", "/v1/software"): ALLOW,
    ("POST", "/v1/software/check"): ALLOW,
    ("POST", "/v1/software/download"): BLOCK,
    ("POST", "/v1/software/install"): BLOCK,
    ("POST", "/v1/software/branch"): BLOCK,
    ("POST", "/v1/software/uninstall"): BLOCK,
    ("GET", "/v1/models/active"): ALLOW,
    ("GET", "/v1/models"): ALLOW,
    ("POST", "/v1/models/swap"): BLOCK,
    ("POST", "/v1/models/check-updates"): ALLOW,
    ("POST", "/v1/models/download"): BLOCK,
    ("GET", "/v1/osm/tiles"): ALLOW,
    ("POST", "/v1/osm/tiles/download"): BLOCK,
    ("GET", "/v1/osm/tiles/progress"): ALLOW,
    ("POST", "/v1/osm/tiles/cancel"): ALLOW,
    ("DELETE", "/v1/osm/tiles/{lat}/{lon}"): BLOCK,
    ("GET", "/v1/plugins/repo"): ALLOW,
    ("POST", "/v1/plugins/repo"): BLOCK,
    ("POST", "/v1/plugins/repo/install"): BLOCK,
    ("GET", "/v1/plugins"): ALLOW,
    ("POST", "/v1/plugins/{plugin_id}/toggle"): BLOCK,
    ("POST", "/v1/plugins/{plugin_id}/param"): BLOCK,
    ("GET", "/v1/updates/check"): ALLOW,
    ("POST", "/v1/updates/apply"): BLOCK,
    ("GET", "/v1/ssh-keys"): ALLOW,
    ("POST", "/v1/ssh-keys"): ALLOW,
    ("DELETE", "/v1/ssh-keys"): ALLOW,
    ("GET", "/v1/dashboard/telemetry/{routeName}/{segments}"): BLOCK,
    ("GET", "/ws/dashboard"): ALLOW,
    ("GET", "/v1/route/{routeName}/signals/catalog"): BLOCK,
    ("GET", "/v1/route/{routeName}/signals/data/{msgType}/{segments}"): BLOCK,
    ("GET", "/v1/route/{routeName}/signals/all/{segments}"): BLOCK,
    ("GET", "/v1/screenshots"): ALLOW,
    ("GET", "/v1/screenshots/at/{epoch}"): ALLOW,
    ("GET", "/v1/screenshots/{filename}"): ALLOW,
    ("DELETE", "/v1/screenshots/{filename}"): ALLOW,
    ("POST", "/v1/route/{routeName}/clips"): BLOCK,
    ("GET", "/v1/route/{routeName}/clips"): ALLOW,
    ("GET", "/v1/clips"): ALLOW,
    ("GET", "/v1/clips/{filename}"): BLOCK,
    ("DELETE", "/v1/clips/{filename}"): BLOCK,
    ("GET", "/connectdata/{path}"): ALLOW,
    ("GET", "/{path}"): ALLOW,
}

_PLACEHOLDER_VALUES = {"dongleId": "test123", "lat": "31", "lon": "121", "index": "0",
                       "segment": "0", "segments": "0,1", "epoch": "1700000000",
                       "path": "some/page", "camera_type": "fcamera"}


def _registered_routes(app):
    return {(r.method, r.resource.canonical) for r in app.router.routes()}


def _concrete_paths(canonical):
    names = [canonical]
    if "{routeName}" in canonical:
        names = [canonical.replace("{routeName}", ROUTE), canonical.replace("{routeName}", ENCODED_ROUTE)]
    return [re.sub(r"\{(\w+)\}", lambda m: _PLACEHOLDER_VALUES.get(m.group(1), "x"), n) for n in names]


def test_every_registered_route_has_an_onroad_decision(app):
    registered = _registered_routes(app)
    undecided = {(m, p) for m, p in registered if m != "HEAD"} - set(ONROAD_TABLE)
    assert not undecided, f"decide onroad behaviour for: {sorted(undecided)}"
    stale = set(ONROAD_TABLE) - registered
    assert not stale, f"table lists routes that no longer exist: {sorted(stale)}"


@pytest.mark.asyncio
async def test_onroad_decision_for_every_registered_route(stub_client, app, onroad):
    c = await stub_client
    wrong = []
    for method, canonical in sorted(_registered_routes(app)):
        expected = ONROAD_TABLE.get(("GET" if method == "HEAD" else method, canonical))
        if expected is None:
            continue   # reported by test_every_registered_route_has_an_onroad_decision
        for path in _concrete_paths(canonical):
            resp = await _send(c, method, path)
            if expected is BLOCK and resp.status != 409:
                wrong.append(f"{method} {path}: {resp.status}, expected 409")
            elif expected is ALLOW:
                if resp.status != 200:
                    wrong.append(f"{method} {path}: {resp.status}, expected to reach handler")
                elif method != "HEAD" and (await resp.json())["reached"] != canonical:
                    wrong.append(f"{method} {path}: routed to {(await resp.json())['reached']}")
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
async def test_every_registered_route_reaches_handler_offroad(stub_client, app, isolate_params):
    _set(isolate_params, IsOffroad="1")
    c = await stub_client
    refused = []
    for method, canonical in sorted(_registered_routes(app)):
        for path in _concrete_paths(canonical):
            resp = await _send(c, method, path)
            if resp.status == 409:
                refused.append(f"{method} {path}")
    assert not refused, refused


@pytest.mark.asyncio
async def test_experimental_mode_is_not_a_toggle(client, isolate_params):
    """openpilot v1.0 deleted the ExperimentalMode param (autospeed is always on)."""
    c = await client
    assert "ExperimentalMode" not in await (await c.get("/v1/toggles")).json()
    resp = await c.post("/v1/toggles", json={"key": "ExperimentalMode", "value": True})
    assert resp.status == 400
    assert not (isolate_params / "ExperimentalMode").exists()
