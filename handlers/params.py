import json
import logging
import sys

from aiohttp import web

from config import OPENPILOT_DIR as _OPENPILOT_DIR, PARAMS_DIR
from handler_helpers import (error_response, parse_json, plugin_installed, read_param, read_plugin_param,
                             write_param, write_plugin_param)
from handlers.middleware import is_onroad

logger = logging.getLogger("connect")


async def handle_lateral_delay(request: web.Request) -> web.Response:
    """GET /v1/lateral-delay — read LiveDelay capnp param."""
    path = f"{PARAMS_DIR}/LiveDelay"
    try:
        raw = open(path, "rb").read()
    except FileNotFoundError:
        return web.json_response({"status": "no data"})

    try:
        sys.path.insert(0, _OPENPILOT_DIR) if _OPENPILOT_DIR not in sys.path else None
        from openpilot.cereal import log
        with log.Event.from_bytes(raw) as msg:
            ld = msg.lateralDelay
            return web.json_response({
                "lateralDelay": round(ld.lateralDelay, 4),
                "lateralDelayEstimate": round(ld.lateralDelayEstimate, 4),
                "lateralDelayEstimateStd": round(ld.lateralDelayEstimateStd, 6),
                "validBlocks": ld.validBlocks,
                "status": str(ld.status),
                "calPerc": ld.calPerc,
            })
    except Exception as e:
        logger.warning("Failed to decode LiveDelay: %s", e)
        return error_response(str(e), 500)


# ── Toggles panel ─────────────────────────────────────────────

TOGGLE_PARAMS = [
    "OpenpilotEnabledToggle",
    "DisengageOnAccelerator", "IsLdwEnabled", "AlwaysOnDM",
    "RecordFront", "RecordAudio", "IsMetric", "LongitudinalPersonality",
    # Cat-eye headless mode
    "CatEyePhoneRequired",
    # Developer toggles
    "AdbEnabled", "SshEnabled",
    "JoystickDebugMode", "LongitudinalManeuverMode",
    "AlphaLongitudinalEnabled",
]

# Plugin params served via the toggles panel:
# key → (plugin_id, param_name) stored in /data/plugins-runtime/<id>/data/
_PLUGIN_TOGGLE_PARAMS = {
    "CatEyePhoneRequired": ("phone_display", "CatEyePhoneRequired"),
}

# Toggles the stock settings UI greys out while driving: offroad-only
# (AdbEnabled, JoystickDebugMode, LongitudinalManeuverMode; the manager reads
# the last two live and swaps controlsd out) or locked while engaged
# (AlphaLongitudinalEnabled, OpenpilotEnabledToggle, RecordFront, RecordAudio:
# the recorders only pick the change up on restart). COD only knows onroad, so
# it locks them for the whole drive.
# COD's own settings served via the toggles panel: key → RouteStore setting.
# Stored in COD's state file (.route_metadata.json), never in the params dir,
# where openpilot's Params::clearAll unlinks every unregistered key. The Cod
# prefix keeps them from being mistaken for openpilot params.
COD_SETTING_TOGGLES = {
    "CodReverseGeocode": "reverse_geocode",
}

ONROAD_LOCKED_TOGGLES = frozenset({
    "AdbEnabled", "JoystickDebugMode", "LongitudinalManeuverMode",
    "AlphaLongitudinalEnabled", "OpenpilotEnabledToggle",
    "RecordFront", "RecordAudio",
})

# Mutual exclusion pairs — toggling one ON turns the other OFF
_TOGGLE_MUTEX = {
    "JoystickDebugMode": "LongitudinalManeuverMode",
    "LongitudinalManeuverMode": "JoystickDebugMode",
}

async def handle_toggles_get(request: web.Request) -> web.Response:
    """GET /v1/toggles — read all toggle params."""
    result = {}
    for key in TOGGLE_PARAMS:
        if key in _PLUGIN_TOGGLE_PARAMS:
            plugin_id, param_name = _PLUGIN_TOGGLE_PARAMS[key]
            result[key] = read_plugin_param(plugin_id, param_name) == "1"
        elif key == "LongitudinalPersonality":
            raw = read_param(key)
            result[key] = int(raw) if raw else 2  # default: Relaxed
        else:
            result[key] = read_param(key) == "1"
    store = request.app["store"]
    for key, setting in COD_SETTING_TOGGLES.items():
        result[key] = store.get_setting(setting)
    return web.json_response(result)


async def handle_toggles_set(request: web.Request) -> web.Response:
    """POST /v1/toggles — set a toggle param or a COD setting."""
    body = await parse_json(request)
    key = body.get("key", "")
    value = body.get("value")
    if key in COD_SETTING_TOGGLES:
        if not request.app["store"].set_setting(COD_SETTING_TOGGLES[key], bool(value)):
            return error_response("Could not save the setting", 500)
        return web.json_response({"status": "ok", "key": key, "value": bool(value)})
    if key not in TOGGLE_PARAMS:
        raise web.HTTPBadRequest(text=json.dumps({"error": f"Unknown toggle: {key}"}))
    touched = {key, _TOGGLE_MUTEX[key]} if value and key in _TOGGLE_MUTEX else {key}
    if touched & ONROAD_LOCKED_TOGGLES and is_onroad():
        return web.json_response(
            {"error": "Vehicle is driving — this toggle can only be changed offroad",
             "isOnroad": True},
            status=409,
        )
    try:
        if key in _PLUGIN_TOGGLE_PARAMS:
            plugin_id, param_name = _PLUGIN_TOGGLE_PARAMS[key]
            write_plugin_param(plugin_id, param_name, "1" if value else "0")
        elif key == "LongitudinalPersonality":
            write_param(key, str(int(value)))
        else:
            write_param(key, "1" if value else "0")
        # Mutual exclusion: if turning one on, turn the other off
        if value and key in _TOGGLE_MUTEX:
            write_param(_TOGGLE_MUTEX[key], "0")
    except Exception as e:
        return error_response(str(e), 500)
    return web.json_response({"status": "ok", "key": key, "value": value})


PARAMS = {
    "LongitudinalPersonality": {"type": "int", "label": "Driving Personality", "default": 2},
    # speedlimitd's curve target in m/s2, "0" = its default. The options are the dashboard tile's.
    "MapdCurveTargetLatAccel": {"type": "choice", "label": "Curve Comfort", "plugin": "speedlimitd",
                                "choices": ("0", "1.5", "2.0")},
}


def _read_choice(meta, key):
    """The option the stored number stands for, or None when it is none of them."""
    raw = read_plugin_param(meta["plugin"], key) or "0"
    try:
        value = float(raw)
    except ValueError:
        return None
    return next((c for c in meta["choices"] if float(c) == value), None)


async def handle_params_get(request: web.Request) -> web.Response:
    """GET /v1/params — the dashboard tiles' settings (openpilot params and plugin params)."""
    result = {}
    for key, meta in PARAMS.items():
        if meta["type"] == "choice":
            if plugin_installed(meta["plugin"]):
                result[key] = _read_choice(meta, key)
            continue
        raw = read_param(key)
        if meta["type"] == "bool":
            result[key] = raw == "1"
        elif meta["type"] == "int":
            result[key] = int(raw) if raw else meta.get("default", 0)
        else:
            result[key] = raw
    return web.json_response(result)


async def handle_params_set(request: web.Request) -> web.Response:
    """POST /v1/params — set a single param {key, value}"""
    body = await parse_json(request)
    key = body.get("key")
    value = body.get("value")
    if key not in PARAMS:
        raise web.HTTPBadRequest(text=json.dumps({"error": f"Unknown param: {key}"}))
    meta = PARAMS[key]
    if meta["type"] == "choice":
        if not plugin_installed(meta["plugin"]):
            return error_response(f"Plugin not installed: {meta['plugin']}", 404)
        if not isinstance(value, str) or value not in meta["choices"]:
            raise web.HTTPBadRequest(text=json.dumps({"error": f"{key} must be one of {list(meta['choices'])}"}))
        write_plugin_param(meta["plugin"], key, value)
        return web.json_response({"status": "ok", "key": key, "value": value})
    if meta["type"] == "bool":
        raw = "1" if value else "0"
    else:
        try:
            raw = str(int(value))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=json.dumps({"error": f"{key} must be an integer"}))
    write_param(key, raw)
    return web.json_response({"status": "ok", "key": key, "value": value})
