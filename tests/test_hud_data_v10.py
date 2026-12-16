"""HUD data extraction against the real openpilot v1.0 cereal schema.

v1.0 moved selfdriveState.experimentalMode into a `deprecated` group, so a
plain `sd.experimentalMode` raises AttributeError. The extractor swallows
per-frame errors, so the symptom was silently dropped frames.

Needs the real cereal (the catpilot tree on PYTHONPATH); skipped without it.
"""

import os

import pytest

pytest.importorskip("capnp")

try:
    from openpilot.cereal import log
except Exception:  # pragma: no cover - no openpilot tree
    pytest.skip("openpilot tree not on PYTHONPATH", allow_module_level=True)

from handlers import hud_data

N_PTS = 33
XS = [float(i * 3) for i in range(N_PTS)]


def _ev(which, t_ns):
    ev = log.Event.new_message(logMonoTime=t_ns)
    return ev, ev.init(which)


def _rlog(experimental_in_deprecated=False, n_model=12):
    """Bytes of a minimal rlog: calibration, brand, state, then modelV2 frames."""
    msgs = []

    ev, cal = _ev("extrinsicsCalibration", 1)
    cal.rpyCalib = [0.0, 0.0, 0.0]
    cal.height = [1.22]
    msgs.append(ev)

    ev, cp = _ev("carParams", 2)
    cp.brand = "bmw"
    msgs.append(ev)

    ev, cs = _ev("carState", 3)
    cs.vEgo = 12.5
    cs.cruiseState.speed = 25.0
    cs.cruiseState.enabled = True
    msgs.append(ev)

    ev, cc = _ev("carControl", 4)
    cc.actuators.accel = 0.4
    msgs.append(ev)

    ev, sd = _ev("selfdriveState", 5)
    sd.enabled = True
    sd.alertText1 = "hello"
    if experimental_in_deprecated:
        sd.deprecated.experimentalMode = True
    msgs.append(ev)

    for i in range(n_model):
        ev, m = _ev("modelV2", 10 + i * 50_000_000)
        for attr in ("position",):
            p = getattr(m, attr)
            p.x, p.y, p.z = XS, [0.0] * N_PTS, [0.0] * N_PTS
        m.init("laneLines", 4)
        for ll in m.laneLines:
            ll.x, ll.y, ll.z = XS, [1.8] * N_PTS, [0.0] * N_PTS
        m.laneLineProbs = [0.9] * 4
        m.init("roadEdges", 2)
        for re in m.roadEdges:
            re.x, re.y, re.z = XS, [3.5] * N_PTS, [0.0] * N_PTS
        m.roadEdgeStds = [0.5, 0.5]
        msgs.append(ev)

    return b"".join(e.to_bytes() for e in msgs)


@pytest.mark.parametrize("old_experimental", [False, True], ids=["v10-log", "v0112-log-with-experimentalMode"])
def test_frames_are_not_dropped(tmp_path, old_experimental):
    path = tmp_path / "rlog"
    path.write_bytes(_rlog(experimental_in_deprecated=old_experimental))
    frames, calib, height, brand = hud_data._extract_hud_segment(str(path), 0)
    assert len(frames) == 3  # every 4th of 12 modelV2 frames
    f = frames[0]
    assert f["vEgo"] == 12.5
    assert f["sdEnabled"] is True
    assert f["alertText1"] == "hello"
    assert f["accelCmd"] == pytest.approx(0.4)
    assert brand == "bmw" and f["brand"] == "bmw"
    assert f["model"]["path"]
    assert "exp" not in f  # experimental mode no longer exists


OLD_RLOG = "/home/oxygen/catpilot-dev/data/drive_report/routes/000005b6--1c2dbc0066--10/rlog.zst"


@pytest.mark.skipif(not os.path.isfile(OLD_RLOG), reason="recorded v0.11.2 route not available")
def test_recorded_v0112_rlog_still_yields_frames():
    """A real 0.11.2 rlog (experimentalMode, accelBoost@40, old alert ordinals
    in the data) decodes with the v1.0 schema."""
    frames, calib, height, brand = hud_data._extract_hud_segment(OLD_RLOG, 10)
    assert len(frames) > 250
    assert calib is not None and brand == "bmw"
    assert all("exp" not in f for f in frames)
