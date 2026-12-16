"""Live dashboard poller (/ws/dashboard) against v0.11.2 cereal messages.

The live path and the replay extractor read the same messages, so they must
agree on field names and units: carControl.actuators has `torque` (there is
no `steer`), and peripheralState.voltage is millivolts.
"""

import asyncio
import sys
import threading
import types
from types import SimpleNamespace

import pytest

import handlers.dashboard as dash
import log_parser


def _car_state(v_ego=12.5):
    return SimpleNamespace(
        vEgo=v_ego, steeringAngleDeg=-3.25, gasPressed=False, brakePressed=True,
        cruiseState=SimpleNamespace(speed=27.78, enabled=True),
    )


def _car_control(torque=0.42, accel=-0.8):
    # SimpleNamespace raises AttributeError for a missing field, as capnp does.
    return SimpleNamespace(actuators=SimpleNamespace(torque=torque, accel=accel))


class FakeSubMaster:
    def __init__(self, services=None, car_control=None):
        self.data = {
            "carState": _car_state(),
            "carControl": car_control or _car_control(),
            "selfdriveState": SimpleNamespace(state="enabled", enabled=True),
            "peripheralState": SimpleNamespace(voltage=12340),
        }
        self.updated = {"carState": True}
        self.logMonoTime = {"carState": 5_250_000_000}
        self.updates = 0

    def __getitem__(self, name):
        return self.data[name]

    def update(self, timeout=0):
        self.updates += 1


def test_live_sample_reads_v0112_fields():
    msg = dash._live_sample(FakeSubMaster())
    assert msg["steerCmd"] == 0.42
    assert msg["accelCmd"] == -0.8
    assert msg["voltage"] == 12.34
    assert msg["t"] == 5.25
    assert msg["vEgo"] == 12.5
    assert msg["cruiseEnabled"] is True
    assert msg["sdState"] == "enabled"


def test_live_sample_has_the_replay_fields():
    """Widgets are shared between live and replay, so the keys must match."""
    live = dash._live_sample(FakeSubMaster())
    replay = log_parser.dashboard_sample(0.0, _car_state(), 0.0, 0.0, "", False, 0.0)
    assert set(live) == set(replay)


def test_old_log_steer_field_still_read():
    cc = SimpleNamespace(actuators=SimpleNamespace(steer=0.3, accel=0.1))
    assert log_parser.dashboard_commands(cc) == (0.3, 0.1)


def _install_fake_messaging(monkeypatch, submaster_factory):
    messaging = types.ModuleType("openpilot.cereal.messaging")
    messaging.SubMaster = submaster_factory
    cereal = types.ModuleType("openpilot.cereal")
    cereal.messaging = messaging
    openpilot = types.ModuleType("openpilot")
    openpilot.cereal = cereal
    monkeypatch.setitem(sys.modules, "openpilot", openpilot)
    monkeypatch.setitem(sys.modules, "openpilot.cereal", cereal)
    monkeypatch.setitem(sys.modules, "openpilot.cereal.messaging", messaging)


def test_poller_publishes_a_sample(monkeypatch):
    stop = threading.Event()

    class OneShot(FakeSubMaster):
        def update(self, timeout=0):
            super().update(timeout)
            if self.updates > 1:
                stop.set()

    _install_fake_messaging(monkeypatch, OneShot)
    latest = {"msg": None}
    dash._sm_poller(latest, stop)
    assert latest["msg"]["steerCmd"] == 0.42
    assert latest["msg"]["voltage"] == 12.34


def test_poller_survives_a_message_it_cannot_read(monkeypatch, caplog):
    """A bad sample is logged and skipped; the next good one is still sent."""
    stop = threading.Event()

    class BadThenGood(FakeSubMaster):
        def update(self, timeout=0):
            super().update(timeout)
            if self.updates == 1:
                self.data["carControl"] = SimpleNamespace(actuators=SimpleNamespace())
            elif self.updates == 2:
                self.data["carControl"] = _car_control(torque=0.11)
            else:
                stop.set()

    _install_fake_messaging(monkeypatch, BadThenGood)
    latest = {"msg": None}
    with caplog.at_level("WARNING", logger="connect.dashboard"):
        dash._sm_poller(latest, stop)
    assert latest["msg"]["steerCmd"] == 0.11
    assert any("live sample" in r.getMessage() for r in caplog.records)


# ─── the socket itself ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_socket_closes_when_the_client_closes(client, monkeypatch):
    """The handler must read the socket: an unread close frame leaves the
    server streaming and the client's close handshake waiting forever."""
    # Stream the mock telemetry: with a real openpilot tree on the path the live
    # SubMaster path would wait for a driving stack that is not running here.
    monkeypatch.setitem(sys.modules, "openpilot.cereal.messaging", None)
    c = await client
    ws = await c.ws_connect("/ws/dashboard")
    msg = await asyncio.wait_for(ws.receive_json(), 2)
    assert "vEgo" in msg and "voltage" in msg
    await asyncio.wait_for(ws.close(), 2)
    assert ws.closed
