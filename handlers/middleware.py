"""CORS and onroad-safety middleware for aiohttp."""

import logging
import re

from aiohttp import web

from handler_helpers import read_param

logger = logging.getLogger("connect")


@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        resp = web.Response()
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    return resp


# Endpoints that change the device or the openpilot install. COD must never
# touch a moving car, and a UI-side check cannot guarantee that — a page opened
# while parked goes stale, and the API is reachable directly. Enforced here so
# no individual handler can forget it.
_ONROAD_FORBIDDEN = re.compile(
    r"^/v1/("
    r"device/(reboot|poweroff|language)"
    r"|software/(download|install|branch|uninstall)"
    r"|models/(swap|download)"
    r"|updates/apply"
    r"|plugins/"          # toggle, param, repo, repo/install
    r"|route/[^/]+/hud/prerender"  # heavy headless render — competes with driving stack
    r"|route/[^/]+/clips"          # queues a hardware encode job and pins footage
    r"|clips/"                     # deleting a clip is a storage change, not a driving-time action
    r"|route/[^/]+/screenshot"     # HEVC -> mp4 mux, frame decode and log parse
    r"|route/[^/]+/scan"           # qlog parse of every segment
    r"|mapd/update"                # replaces the running mapd binary
    r"|mapd/tiles/(?!cancel$)"     # speedlimitd reads the tiles while driving; cancel stays open
    r")"
)

_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

# Reads that cost seconds of CPU on the device — decompressing and parsing
# rlogs, or tarring whole routes. They change nothing, but they compete with
# the driving stack on a machine that is also running the car, and a browser
# left open on a route page issues them in bulk (HUD overlay prefetch walks
# every segment). Route listings and metadata stay available while driving.
# Clips: downloading a finished clip streams a large file off the device, so
# GET /v1/clips/<file> is refused; the listings (GET /v1/clips and
# GET /v1/route/{r}/clips) are cheap and stay open.
_ONROAD_FORBIDDEN_READ = re.compile(
    r"^/v1/("
    r"route/[^/]+/("
    r"hud_data"          # rlog extraction, seconds of CPU per segment
    r"|frame"            # frame extraction; also frame_times/ rlog parse
    r"|signals/"         # rlog parse per segment
    r"|download"         # tars whole-route media
    r"|camera/"          # HEVC -> mp4 mux (ffmpeg)
    r"|mjpeg"            # continuous ffmpeg transcode
    r"|qcamera"          # qcamera.m3u8 + qcamera_hls/ segments (ffmpeg)
    r"|hud/video"        # finished HUD render download, same cost as a clip download
    r")"
    r"|clips/[^/]+"      # finished-clip download
    r"|dashboard/telemetry/"  # log parse per segment
    r")"
)


def is_onroad() -> bool:
    """True when openpilot reports the vehicle is driving.

    openpilot writes only IsOffroad since "single IsOffroad param"; IsOnroad
    is the fallback for older bases that predate it.
    """
    offroad = read_param("IsOffroad")
    if offroad:
        return offroad != "1"
    return read_param("IsOnroad") == "1"


@web.middleware
async def onroad_guard_middleware(request, handler):
    # Match the route's pattern, not the request path: an encoded slash in a
    # path variable ("dongle%2Fdate") decodes into an extra path segment.
    # Unmatched requests have no resource and end in a 404/405 anyway.
    resource = request.match_info.route.resource
    pattern = resource.canonical if resource is not None else ""
    blocked = (
        (request.method in _MUTATING and _ONROAD_FORBIDDEN.match(pattern))
        or (request.method in ("GET", "HEAD") and _ONROAD_FORBIDDEN_READ.match(pattern))
    )
    if blocked and is_onroad():
        logger.warning("Refused %s %s — vehicle is onroad", request.method, request.path)
        return web.json_response(
            {"error": "Vehicle is driving — this action is unavailable onroad",
             "isOnroad": True},
            status=409,
        )
    return await handler(request)
