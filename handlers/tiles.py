import asyncio
import json
import threading

from aiohttp import web

from handler_helpers import error_response, parse_json
import tile_manager

async def handle_tile_list(request: web.Request) -> web.Response:
    """GET /v1/osm/tiles — the manifest's cells plus every cell on disk, with storage info.

    {manifest_build, reachable, cells: [{lat, lon, installed, available_build,
    update_available, needs_refresh, size_mb, download_mb}], storage}. An unreachable manifest
    is not an error: reachable is false and the on-disk cells are still listed.
    """
    loop = asyncio.get_event_loop()
    tiles = await loop.run_in_executor(None, tile_manager.get_tiles)
    storage = await loop.run_in_executor(None, tile_manager.get_storage_info)
    return web.json_response({**tiles, "storage": storage})


async def handle_tile_download(request: web.Request) -> web.Response:
    """POST /v1/osm/tiles/download — start downloading tiles in background."""
    # Claim before the first await so two quick POSTs cannot both start.
    if not tile_manager.claim_download(0):
        return error_response("Download already in progress", 409)

    try:
        body = await parse_json(request)

        tiles = body.get("tiles", [])
        if not tiles:
            raise web.HTTPBadRequest(text=json.dumps({"error": "No tiles specified"}))

        # Validate tile coordinates
        for t in tiles:
            if "lat" not in t or "lon" not in t:
                raise web.HTTPBadRequest(text=json.dumps({"error": "Each tile must have lat and lon"}))

        threading.Thread(
            target=tile_manager.download_tiles,
            args=(tiles,),
            daemon=True,
        ).start()
    except BaseException:
        tile_manager.release_download()
        raise

    return web.json_response({"status": "started", "total": len(tiles)})


async def handle_tile_progress(request: web.Request) -> web.Response:
    """GET /v1/osm/tiles/progress — poll download progress."""
    return web.json_response(tile_manager.get_progress())


async def handle_tile_cancel(request: web.Request) -> web.Response:
    """POST /v1/osm/tiles/cancel — cancel active download."""
    tile_manager.cancel_download()
    return web.json_response({"status": "cancelling"})


async def handle_tile_delete(request: web.Request) -> web.Response:
    """DELETE /v1/osm/tiles/{lat}/{lon} — delete a downloaded tile."""
    try:
        lat = int(request.match_info["lat"])
        lon = int(request.match_info["lon"])
    except (ValueError, KeyError):
        raise web.HTTPBadRequest(text=json.dumps({"error": "Invalid lat/lon"}))

    loop = asyncio.get_event_loop()
    deleted = await loop.run_in_executor(None, tile_manager.delete_tile, lat, lon)
    if not deleted:
        raise web.HTTPNotFound(text=json.dumps({"error": f"Tile {lat},{lon} not found"}))

    return web.json_response({"status": "deleted", "lat": lat, "lon": lon})
