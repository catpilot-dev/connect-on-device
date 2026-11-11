"""server.py / health.py / spa.py / auth.py fixes: cleanup off the event loop,
/health keeping startup failures, API paths never answered with the SPA."""

import asyncio
import json
import sys
import threading
import warnings
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import health
import server


# ─── Item 2: cleanup runs in an executor ─────────────────────────────

class TestCleanupWorker:
    @pytest.mark.asyncio
    async def test_runs_off_loop_and_survives_errors(self, monkeypatch, caplog):
        loop_thread = threading.current_thread()
        runs = []

        def fake_cleanup(store):
            runs.append(threading.current_thread())
            if len(runs) == 1:
                raise RuntimeError("boom")
            return {"free_bytes": 1, "deleted": []}

        real_sleep = asyncio.sleep
        sleeps = []

        async def fast_sleep(t, *a, **k):
            if t == 300:
                sleeps.append(t)
                if len(sleeps) > 2:
                    raise asyncio.CancelledError
            await real_sleep(0)

        monkeypatch.setattr(server, "run_cleanup", fake_cleanup)
        monkeypatch.setattr(server.asyncio, "sleep", fast_sleep)
        with caplog.at_level("ERROR", logger="connect"), pytest.raises(asyncio.CancelledError):
            await server._cleanup_worker({"store": object()})

        assert len(runs) == 2
        assert all(t is not loop_thread for t in runs)
        assert any("Cleanup error" in r.message and r.exc_info for r in caplog.records)


# ─── Item 8: /health ─────────────────────────────────────────────────

@pytest.fixture
def fresh_health(monkeypatch, tmp_path):
    monkeypatch.setattr(health, "_last_results", [])
    monkeypatch.setattr(health.config, "REALDATA_DIR", str(tmp_path))
    for name in ("OPENPILOT_DIR", "PARAMS_DIR", "COD_CACHE_DIR"):
        monkeypatch.setattr(health.config, name, str(tmp_path))
    monkeypatch.setattr(health.config, "PYTHON_BIN", sys.executable)
    monkeypatch.setattr(health.config, "FFMPEG_BIN", str(tmp_path / "no-ffmpeg"))
    monkeypatch.setattr(health, "check_manager_process",
                        lambda: health._check("manager", health.LEVEL_OK, "ok"))
    return tmp_path


class TestHealthKeepsStartupResults:
    def test_startup_failure_survives_periodic_run(self, fresh_health):
        health.run_startup_checks()
        assert any(r["name"] == "ffmpeg" and r["level"] == "error"
                   for r in health.get_health_status()["checks"])
        health.run_periodic_checks()
        health.run_periodic_checks()
        status = health.get_health_status()
        assert status["status"] == "unhealthy"
        assert [r for r in status["checks"] if r["name"] == "ffmpeg"][0]["level"] == "error"

    def test_later_run_supersedes_same_check(self, fresh_health, monkeypatch):
        monkeypatch.setattr(health, "check_disk_space",
                            lambda *a, **k: health._check("disk_data", health.LEVEL_ERROR, "low"))
        health.run_startup_checks()
        monkeypatch.setattr(health, "check_disk_space",
                            lambda *a, **k: health._check("disk_data", health.LEVEL_OK, "fine"))
        health.run_periodic_checks()
        names = [r["name"] for r in health.get_health_status()["checks"]]
        assert len(names) == len(set(names))
        disk = [r for r in health.get_health_status()["checks"] if r["name"] == "disk_data"]
        assert disk[0]["level"] == "ok"


def _stub_store(tmp_path, n_stubs, n_pending=0, hidden=()):
    from route_store import RouteStore
    for i in range(n_stubs):
        (tmp_path / f"{i + 1:08x}--stub--0").mkdir()
    for i in range(n_pending):
        for seg in (0, 1):
            (tmp_path / f"{0x1000 + i:08x}--multi--{seg}").mkdir()
    (tmp_path / ".route_metadata.json").write_text(json.dumps(
        {"hidden_routes": {lid: 1.0 for lid in hidden}, "routes": {}}))
    with patch.object(RouteStore, "_detect_dongle_id"), patch.object(RouteStore, "_detect_agnos_version"):
        store = RouteStore(str(tmp_path))
        store.scan(force=True)
    return store


class TestRouteStoreCheck:
    def test_stubs_and_hidden_are_not_unenriched(self, tmp_path):
        store = _stub_store(tmp_path, 30, hidden=["00001234--multi"])
        r = health.check_route_store(store)
        assert r["level"] == "ok", r

    def test_many_pending_still_warns(self, tmp_path):
        store = _stub_store(tmp_path, 0, n_pending=21)
        assert health.check_route_store(store)["level"] == "warn"


class TestHealthEndpoint:
    def test_app_build_has_no_bare_function_warning(self, tmp_path):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            server.create_app(str(tmp_path), str(tmp_path / "static"))
        assert not [w for w in caught if "Bare functions" in str(w.message)]

    @pytest.mark.asyncio
    async def test_health_served(self, client):
        c = await client
        resp = await c.get("/health")
        assert resp.status == 200
        assert "status" in await resp.json()


# ─── Item 9: SPA catch-all and API namespaces ────────────────────────

class TestSpaApiPaths:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", [
        "/v1/nonexistent", "/v1/route/00000042--abc123/enrich", "/v1.1/devices/x/nope",
        "/v2/nothing", "/ws/nothing",
    ])
    async def test_api_paths_get_json_404(self, client, path):
        c = await client
        resp = await c.get(path)
        assert resp.status == 404
        assert resp.content_type == "application/json"
        assert "error" in await resp.json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/", "/route/00000042--abc123", "/settings", "/v1"])
    async def test_app_paths_still_get_spa(self, client, path):
        c = await client
        resp = await c.get(path)
        assert resp.status == 200
        assert "test" in await resp.text()


# ─── Item 10: device type from the newest route ──────────────────────

class TestDeviceType:
    def test_most_recent_route_wins(self, mock_store):
        from handlers.auth import _device_dict
        mock_store._metadata["00000042--abc123"]["device_type"] = "tici"
        mock_store._metadata["00000100--def456"]["device_type"] = "mici"
        assert _device_dict(mock_store)["device_type"] == "four"
        mock_store._metadata["00000100--def456"].pop("device_type")
        assert _device_dict(mock_store)["device_type"] == "three"
