import asyncio
import json
import logging
import os
from contextlib import suppress
from pathlib import Path

from aiohttp import web

from handler_helpers import error_response, get_route_or_404, resolve_route_name
from handlers.middleware import is_onroad

logger = logging.getLogger("connect")

# ─── HUD video rendering state ───────────────────────────────────────
# fullname -> {proc, status_file, log, output, partial, start, end, watcher,
#              cancelled?, error?}; proc is None while the render is spawning.
# At most one render runs across all routes: they share hud_cache/preview.jpg,
# and a C3 cannot afford two UI replays and x264 encoders at once.
_hud_prerender_tasks: dict = {}

from config import (COD_HUD_CACHE_DIR,
                     OPENPILOT_DIR as _OPENPILOT_DIR_STR,
                     PYTHON_BIN)

HUD_CACHE_DIR = Path(COD_HUD_CACHE_DIR)
RENDER_SCRIPT_HEADLESS = Path(__file__).parent.parent / "render_clip_headless.py"
OPENPILOT_DIR = Path(_OPENPILOT_DIR_STR)

# Names what the render varies with: clip()'s BIG layout at its fixed 20 fps.
# A new tag orphans older renders; the HUD cache cap evicts them.
RENDER_TAG = "big20"

# Rough figures shown before a render starts, not measurements: the recorder
# encodes x264 at CRF 23, so size varies with content, and the render speed
# has not been measured for the current recorder (0.2x is carried over; the
# frontend's own estimate uses the same factor).
EST_BITRATE_MBPS = 3.0
EST_RENDER_SPEED = 0.2
EST_SETUP_SEC = 15

RENDER_POLL_SEC = 2.0          # how often a running render checks for onroad
RENDER_STOP_TIMEOUT_SEC = 10   # SIGTERM grace before SIGKILL
STDERR_TAIL_BYTES = 300


def _get_render_script() -> Path | None:
    """Get the headless render script, or None if it can't run here.

    Requires raylib_nb (openpilot v1.0's raylib bindings, with the headless
    backend the render uses) and the openpilot UI script.
    """
    try:
        import raylib_nb  # noqa: F401
    except ImportError:
        return None
    if not (OPENPILOT_DIR / "openpilot/selfdrive/ui/ui.py").is_file():
        return None
    if RENDER_SCRIPT_HEADLESS.exists():
        return RENDER_SCRIPT_HEADLESS
    return None


def _is_render_available() -> bool:
    """Check if any render backend is available."""
    return _get_render_script() is not None


# ─── HUD pre-render endpoints ────────────────────────────────────────

def _parse_range(start, end) -> tuple[int, int]:
    """Whole seconds, as clip() renders them. Raises TypeError/ValueError/OverflowError."""
    return round(float(start)), round(float(end))


def _hud_cache_path(fullname: str, start: int, end: int) -> Path:
    """Build the cache path for a rendered HUD video."""
    safe = fullname.replace("/", "_")
    return HUD_CACHE_DIR / f"{safe}_{start}_{end}_{RENDER_TAG}.mp4"


def _partial_path(output: Path) -> Path:
    """Where the recorder writes until the render finishes; must match
    render_clip_headless._partial_output."""
    return output.with_suffix(".partial.mp4")


def _read_status_file(path: str) -> dict | None:
    """Read a render status JSON file."""
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return None


def _task_running(task: dict) -> bool:
    proc = task["proc"]
    return not task.get("cancelled") and (proc is None or proc.returncode is None)


def render_busy() -> bool:
    """True while a HUD render is being spawned or its process is still alive.

    The background workers (screenshots, clips) yield to it.
    """
    for task in _hud_prerender_tasks.values():
        proc = task["proc"]
        if proc is None:
            if not task.get("cancelled"):
                return True
        elif proc.returncode is None:
            return True
    return False


def _stderr_tail(path: str) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - STDERR_TAIL_BYTES))
            data = f.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace").replace("\r", "\n").strip()


def _remove_render_files(task: dict, *keys: str):
    """Unlink the task's files named by keys, unless a newer render of the same
    range has taken them over."""
    if any(t is not task and t["partial"] == task["partial"]
           for t in _hud_prerender_tasks.values()):
        return
    for key in keys:
        with suppress(OSError):
            Path(task[key]).unlink(missing_ok=True)


async def _stop_render(task: dict):
    """SIGTERM the render (its handler records the error and cleans up), SIGKILL
    if it is still running after RENDER_STOP_TIMEOUT_SEC, and reap it."""
    proc = task["proc"]
    if proc is None or proc.returncode is not None:
        return
    with suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=RENDER_STOP_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


async def _watch_render(task: dict):
    """Stop the render if the car goes onroad; drop its partial output unless it finished."""
    proc = task["proc"]
    while True:
        try:
            await asyncio.wait_for(proc.wait(), timeout=RENDER_POLL_SEC)
            break
        except asyncio.TimeoutError:
            pass
        if is_onroad():
            task["error"] = "Render stopped: the car went onroad"
            logger.info("HUD render stopped for onroad: %s", task["output"])
            await _stop_render(task)
            break
    status = _read_status_file(task["status_file"]) or {}
    if status.get("status") == "complete" and Path(task["output"]).is_file():
        _remove_render_files(task, "log")
    else:
        _remove_render_files(task, "partial")


async def handle_hud_prerender(request: web.Request) -> web.Response:
    """POST /v1/route/{routeName}/hud/prerender — start HUD video rendering via openpilot UI."""
    import sys

    route_name, route, store = get_route_or_404(request)

    fullname = route["fullname"]
    max_seg = route["maxqlog"]

    # Parse range from body
    try:
        body = await request.json()
    except Exception:
        body = {}

    try:
        start_sec, end_sec = _parse_range(body.get("start", 0), body.get("end", (max_seg + 1) * 60))
    except (TypeError, ValueError, OverflowError):
        return error_response("Invalid time range")
    duration = end_sec - start_sec
    if duration <= 0:
        return error_response("Invalid time range")

    if not _is_render_available():
        raise web.HTTPServiceUnavailable(
            text=json.dumps({"error": "HUD rendering not available (missing raylib_nb or ui.py)"}))

    estimates = {
        "estimated_mb": round(duration * EST_BITRATE_MBPS / 8),
        "wall_duration": round(duration / EST_RENDER_SPEED + EST_SETUP_SEC),
    }

    # Only a finished render is ever at the cache path
    cache_mp4 = _hud_cache_path(fullname, start_sec, end_sec)
    if cache_mp4.is_file():
        return web.json_response({
            "status": "complete", "elapsed_sec": duration, "total_sec": duration, **estimates,
        })

    existing = _hud_prerender_tasks.get(fullname)
    if existing and _task_running(existing) and (existing["start"], existing["end"]) == (start_sec, end_sec):
        status_data = _read_status_file(existing["status_file"]) or {}
        return web.json_response({
            "status": "rendering", "elapsed_sec": status_data.get("elapsed_sec", 0),
            "total_sec": duration, **estimates,
        })

    if any(fn != fullname and _task_running(t) for fn, t in _hud_prerender_tasks.items()):
        return error_response("A HUD video for another route is still rendering", 409)

    # Reserve the slot before the first await so a concurrent request sees it
    HUD_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    local_id = route["_local_id"]
    dongle_id = route["dongle_id"]
    stem = HUD_CACHE_DIR / f"{local_id}_{start_sec}_{end_sec}"
    task = {
        "proc": None,
        "status_file": f"{stem}.status.json",
        "log": f"{stem}.log",
        "output": str(cache_mp4),
        "partial": str(_partial_path(cache_mp4)),
        "start": start_sec,
        "end": end_sec,
    }
    _hud_prerender_tasks[fullname] = task

    # Same route, different range: replace the running render
    if existing and _task_running(existing):
        existing["cancelled"] = True
        await _stop_render(existing)
        _remove_render_files(existing, "partial", "status_file", "log")
    if task.get("cancelled"):
        return error_response("HUD render was cancelled before it started", 409)

    for key in ("status_file", "partial"):
        Path(task[key]).unlink(missing_ok=True)

    # Determine python and script paths
    python_bin = PYTHON_BIN if os.path.isfile(PYTHON_BIN) else sys.executable
    script = str(_get_render_script())

    cmd = [
        python_bin, script,
        "--local-id", local_id,
        "--dongle-id", dongle_id,
        "--data-dir", str(store.data_dir),
        "--start", str(start_sec),
        "--end", str(end_sec),
        "--output", task["output"],
        "--status-file", task["status_file"],
    ]
    logger.info("Launching HUD render: %s (%ds-%ds)", fullname, start_sec, end_sec)

    try:
        with open(task["log"], "wb") as log:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=log,
            )
    except OSError as e:
        if _hud_prerender_tasks.get(fullname) is task:
            del _hud_prerender_tasks[fullname]
        return error_response(f"Failed to start HUD render: {e}", 500)
    task["proc"] = proc

    if task.get("cancelled"):
        await _stop_render(task)
        _remove_render_files(task, "partial", "status_file", "log")
        return error_response("HUD render was cancelled before it started", 409)
    task["watcher"] = asyncio.create_task(_watch_render(task))

    return web.json_response({
        "status": "rendering", "elapsed_sec": 0, "total_sec": duration, **estimates,
    })


async def handle_hud_progress(request: web.Request) -> web.Response:
    """GET /v1/route/{routeName}/hud/progress — check HUD video render progress."""
    route_name = resolve_route_name(request)
    store = request.app["store"]

    # Resolve to fullname (tasks are keyed by fullname)
    route = store.get_route(route_name)
    fullname = route["fullname"] if route else route_name
    task = _hud_prerender_tasks.get(fullname)

    if not task:
        return web.json_response({"status": "idle", "elapsed_sec": 0, "total_sec": 0})

    duration = task["end"] - task["start"]
    if task.get("error"):
        return web.json_response({"status": "error", "error": task["error"],
                                  "elapsed_sec": 0, "total_sec": duration})

    # Read status from the status file written by the render script
    status_data = _read_status_file(task["status_file"]) or {}
    state = status_data.get("status")
    if state == "complete":
        if Path(task["output"]).is_file():
            return web.json_response(status_data)
        return web.json_response({"status": "error", "error": "Output file missing after render",
                                  "elapsed_sec": 0, "total_sec": duration})
    if state == "error":
        return web.json_response(status_data)

    proc = task["proc"]
    if proc is not None and proc.returncode is not None:
        error = f"Render process exited unexpectedly (code {proc.returncode})"
        tail = _stderr_tail(task["log"])
        if tail:
            error += f": {tail}"
        return web.json_response({"status": "error", "error": error,
                                  "elapsed_sec": status_data.get("elapsed_sec", 0),
                                  "total_sec": duration})

    if state == "rendering":
        return web.json_response(status_data)
    return web.json_response({"status": "rendering", "elapsed_sec": 0, "total_sec": duration})


async def handle_hud_render_preview(request: web.Request) -> web.StreamResponse:
    """GET /v1/route/{routeName}/hud/preview — MJPEG stream of live render progress.

    Streams the latest rendered frame as MJPEG while the headless renderer runs.
    The renderer rewrites preview.jpg in the hud_cache dir every 10th frame.
    """
    import asyncio

    route_name = resolve_route_name(request)
    store = request.app["store"]
    route = store.get_route(route_name)
    fullname = route["fullname"] if route else route_name
    task = _hud_prerender_tasks.get(fullname)

    if not task:
        raise web.HTTPNotFound(text="No render in progress")

    preview_path = Path(task["status_file"]).parent / "preview.jpg"

    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "multipart/x-mixed-replace; boundary=renderframe",
            "Cache-Control": "no-cache, no-store",
            "Connection": "close",
        },
    )
    await response.prepare(request)

    boundary = b"--renderframe"
    last_data = b""

    try:
        while True:
            # Check if render is still running
            proc = task.get("proc")
            if proc and proc.returncode is not None:
                break

            # Check for new preview frame (compare content, not mtime — C3 clock unreliable)
            if preview_path.exists():
                try:
                    frame_data = preview_path.read_bytes()
                    if frame_data and frame_data != last_data:
                        last_data = frame_data
                        part = (
                            boundary + b"\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            b"Content-Length: " + str(len(frame_data)).encode() + b"\r\n"
                            b"\r\n"
                        )
                        await response.write(part + frame_data + b"\r\n")
                except Exception:
                    pass

            await asyncio.sleep(0.3)
    except (ConnectionResetError, ConnectionAbortedError, asyncio.CancelledError):
        pass

    return response


async def handle_hud_cancel(request: web.Request) -> web.Response:
    """POST /v1/route/{routeName}/hud/cancel — abort a running HUD video render.

    A finished render stays in the cache.
    """
    route_name = resolve_route_name(request)
    store = request.app["store"]
    route = store.get_route(route_name)
    fullname = route["fullname"] if route else route_name
    task = _hud_prerender_tasks.get(fullname)
    if not task or not _task_running(task):
        _hud_prerender_tasks.pop(fullname, None)
        return web.json_response({"status": "idle"})

    task["cancelled"] = True
    del _hud_prerender_tasks[fullname]
    await _stop_render(task)
    _remove_render_files(task, "partial", "status_file", "log")
    logger.info("HUD render cancelled for %s", fullname)

    return web.json_response({"status": "cancelled"})


async def handle_hud_video(request: web.Request) -> web.Response:
    """GET /v1/route/{routeName}/hud/video?start=&end= — serve the finished HUD MP4 for that range."""
    route_name, route, store = get_route_or_404(request)
    try:
        start_sec, end_sec = _parse_range(request.query["start"], request.query["end"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return error_response("start and end (seconds) are required")

    output_path = _hud_cache_path(route["fullname"], start_sec, end_sec)
    if not output_path.is_file():
        return error_response("No finished HUD render for this range", 404)

    return web.FileResponse(
        output_path,
        headers={
            "Content-Type": "video/mp4",
            "Cache-Control": "no-cache",
        },
    )
