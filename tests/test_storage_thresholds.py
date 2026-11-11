"""COD's reclaim lines scale with the disk so COD acts before openpilot's deleter.

openpilot's deleter (system/loggerd/deleter.py) removes the oldest segment
directories, whatever COD thinks of them, whenever free space is under 5 GiB
or under 10 % of the filesystem. On a large disk 10 % is far above COD's
fixed 20 GiB / 10 GiB lines, so COD never ran and the deleter took the
user's saved routes. The effective lines sit a margin above the deleter's
trigger, with 20 GiB / 10 GiB kept as minimums for small disks.
"""

import json
import os
import shutil
import sys
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import storage_management as sm
from clips import ClipRequestError, check_admission
from route_store import RouteStore

GiB = 1024 ** 3
REAL_TOTAL = 983351140352      # the device's data disk
REAL_FREE = 98647437312        # free space the deleter was holding it at
DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def _deleter_trigger(total):
    """Free bytes below which openpilot's deleter starts deleting."""
    return max(5 * GiB, total / 10)


# ─── The lines themselves ────────────────────────────────────────────

@pytest.mark.parametrize("total", [32 * GiB, 64 * GiB, 128 * GiB, 256 * GiB, REAL_TOTAL])
def test_lines_sit_above_the_deleter_trigger(total):
    phase1, emergency = sm.thresholds_for_total(total)
    assert emergency >= _deleter_trigger(total) + sm.EMERGENCY_MARGIN
    assert phase1 > emergency
    assert phase1 >= sm.MIN_FREE_BYTES and emergency >= sm.EMERGENCY_BYTES


def test_small_disk_keeps_todays_lines():
    assert sm.thresholds_for_total(32 * GiB) == (20 * GiB, 10 * GiB)


def test_emergency_margin_outlasts_one_cleanup_cycle():
    """A comma three records ~0.22 GiB/min (775.76 GiB over 3565 one-minute
    segments); cleanup runs every 5 min, so one cycle consumes ~1.1 GiB."""
    per_cycle = 775.76 * GiB / 3565 * 5
    assert sm.EMERGENCY_MARGIN > per_cycle
    assert sm.PHASE1_MARGIN > 3 * per_cycle


def test_cleanup_thresholds_reads_the_store_disk(tmp_path):
    store = type("S", (), {"data_dir": tmp_path})()
    with patch("storage_management.shutil.disk_usage",
               return_value=DiskUsage(REAL_TOTAL, REAL_TOTAL - REAL_FREE, REAL_FREE)) as du:
        assert sm.cleanup_thresholds(store) == sm.thresholds_for_total(REAL_TOTAL)
    du.assert_called_with(tmp_path)


# ─── A cleanup pass on the real device's disk ────────────────────────

def _make_route(tmp_path, local_id, num_segments=2):   # 1 segment would be an invalid stub
    for n in range(num_segments):
        d = tmp_path / f"{local_id}--{n}"
        d.mkdir(exist_ok=True)
        (d / "rlog.zst").write_bytes(os.urandom(256))
        (d / "qcamera.ts").write_bytes(os.urandom(256))


def _make_store(tmp_path, preserved=()):
    (tmp_path / ".route_metadata.json").write_text(json.dumps({
        "hidden_routes": {}, "preserved_routes": list(preserved), "routes": {}}))
    with patch.object(RouteStore, "_detect_dongle_id"), \
         patch.object(RouteStore, "_detect_agnos_version"):
        store = RouteStore(str(tmp_path))
        store._dongle_id = "test123"
        store.scan(force=True)
    return store


def _real_disk(tmp_path, route_bytes: dict, free=REAL_FREE):
    """The real device's disk: deleting a route gives back its bytes."""
    def usage(_path):
        now_free = free + sum(size for lid, size in route_bytes.items()
                              if not (tmp_path / f"{lid}--0").exists())
        return DiskUsage(REAL_TOTAL, REAL_TOTAL - now_free, now_free)
    return patch("storage_management.shutil.disk_usage", side_effect=usage)


@pytest.fixture
def no_caches(tmp_path):
    with patch("config.COD_CACHE_DIR", str(tmp_path / "nocache")), \
         patch("config.COD_HUD_CACHE_DIR", str(tmp_path / "nohud")), \
         patch("handlers.screenshots.SCREENSHOTS_DIR", str(tmp_path / "noshots")):
        yield


def test_large_disk_reclaims_normal_routes_before_the_deleter(tmp_path, no_caches):
    saved = "00000001--saved0000"          # oldest of all: the deleter's first pick
    normal = [f"0000000{i}--normal{i}00" for i in range(2, 7)]
    for lid in [saved, *normal]:
        _make_route(tmp_path, lid)
    store = _make_store(tmp_path, preserved=[saved])
    sizes = {lid: 4 * GiB for lid in [saved, *normal]}

    with _real_disk(tmp_path, sizes):
        result = sm.run_cleanup(store)

    # 98.6 GB free is short of the phase 1 line by ~9.7 GiB: three 4 GiB routes
    assert [(d["route"], d["reason"]) for d in result["deleted"]] == \
        [(lid, "low_storage") for lid in normal[:3]]
    phase1, _ = sm.thresholds_for_total(REAL_TOTAL)
    assert result["free_bytes"] >= phase1
    assert saved in store._raw and (tmp_path / f"{saved}--0").exists()
    assert all(lid in store._raw for lid in normal[3:])


def test_large_disk_runs_emergency_before_the_deleter(tmp_path, no_caches):
    saved = [f"0000000{i}--saved{i}000" for i in range(1, 4)]
    for lid in saved:
        _make_route(tmp_path, lid)
    store = _make_store(tmp_path, preserved=saved)

    with _real_disk(tmp_path, {lid: 2 * GiB for lid in saved}):
        result = sm.run_cleanup(store)

    # ~2.7 GiB short of the emergency line: the two oldest saved routes go
    assert [(d["route"], d["reason"]) for d in result["deleted"]] == \
        [(lid, "emergency") for lid in saved[:2]]
    _, emergency = sm.thresholds_for_total(REAL_TOTAL)
    assert REAL_FREE < emergency <= result["free_bytes"]
    assert saved[2] in store._raw


# ─── Clip admission ──────────────────────────────────────────────────

def _disk(monkeypatch, total, free):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: DiskUsage(total, total - free, free))


def _store(tmp_path):
    return type("S", (), {"data_dir": tmp_path})()


def test_admission_uses_the_large_disk_emergency_line(tmp_path, monkeypatch):
    # The real disk's emergency line is ~94.6 GiB: 96 GiB free takes a 1 GiB
    # clip but not a 2 GiB one (which the fixed 10 GiB line would allow).
    _disk(monkeypatch, REAL_TOTAL, 96 * GiB)
    with pytest.raises(ClipRequestError) as e:
        check_admission(_store(tmp_path), 2 * GiB)
    assert e.value.status == 409 and "free space" in str(e.value).lower()
    check_admission(_store(tmp_path), 1 * GiB)


def test_admission_allows_landing_exactly_on_the_line(tmp_path, monkeypatch):
    _, emergency = sm.thresholds_for_total(REAL_TOTAL)
    _disk(monkeypatch, REAL_TOTAL, emergency + GiB)
    check_admission(_store(tmp_path), GiB)
    with pytest.raises(ClipRequestError):
        check_admission(_store(tmp_path), GiB + 1)


def test_admission_unchanged_on_a_small_disk(tmp_path, monkeypatch):
    _disk(monkeypatch, 32 * GiB, 10 * GiB + 1000)
    with pytest.raises(ClipRequestError):
        check_admission(_store(tmp_path), 2000)
    check_admission(_store(tmp_path), 1000)
