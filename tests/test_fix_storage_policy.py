"""Cleanup policy: which user.preserve routes COD keeps, and what runs onroad.

user.preserve is set by loggerd on the segment being written when a
userBookmark arrives (one per screen tap) and by COD on a clip's source
segments. COD follows openpilot's deleter: only the newest PRESERVE_COUNT
segments whose xattr is b"1" protect their routes; older tapped routes are
ordinary candidates.

Route reclaim runs whatever the driving state; the cache sweeps wait for
the next offroad pass.
"""

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import storage_management as sm
from route_store import RouteStore

GB = 1024 ** 3


def _make_route(tmp_path, local_id, num_segments=2):
    for seg_num in range(num_segments):
        seg_dir = tmp_path / f"{local_id}--{seg_num}"
        seg_dir.mkdir(exist_ok=True)
        (seg_dir / "rlog.zst").write_bytes(os.urandom(256))
        (seg_dir / "qcamera.ts").write_bytes(os.urandom(256))


def _age(tmp_path, local_id, seconds):
    """Backdate a route's segment dirs and loggerd files."""
    t = time.time() - seconds
    for seg_dir in tmp_path.glob(f"{local_id}--*"):
        for f in seg_dir.iterdir():
            os.utime(f, (t, t))
        os.utime(seg_dir, (t, t))


def _make_store(tmp_path, hidden=None, preserved=None):
    (tmp_path / ".route_metadata.json").write_text(json.dumps({
        "hidden_routes": hidden or {}, "preserved_routes": preserved or [], "routes": {}}))
    with patch.object(RouteStore, "_detect_dongle_id"), \
         patch.object(RouteStore, "_detect_agnos_version"):
        store = RouteStore(str(tmp_path))
        store._dongle_id = "test123"
        store.scan(force=True)
    return store


def _fake_free(bytes_free):
    usage = type("U", (), {"total": 64 * GB, "used": 64 * GB - bytes_free, "free": bytes_free})
    return patch("storage_management.shutil.disk_usage", return_value=usage())


def _xattrs(values: dict):
    """Patch the xattr read: values maps segment dir basename -> xattr bytes."""
    def read(path):
        return values.get(os.path.basename(str(path)))
    return patch("storage_management._read_preserve_xattr", side_effect=read)


def _onroad(value: bool):
    return patch.object(RouteStore, "_is_onroad", staticmethod(lambda: value))


@pytest.fixture
def no_caches(tmp_path):
    with patch("config.COD_CACHE_DIR", str(tmp_path / "nocache")), \
         patch("config.COD_HUD_CACHE_DIR", str(tmp_path / "nohud")), \
         patch("handlers.screenshots.SCREENSHOTS_DIR", str(tmp_path / "noshots")):
        yield


def _lid(n):
    return f"{n:08x}--r{n:06d}"


# ─── The protected set ───────────────────────────────────────────────

class TestProtectedRoutes:
    def test_newest_five_tapped_segments_protect_their_routes(self, tmp_path):
        lids = [_lid(n) for n in range(1, 8)]
        for lid in lids:
            _make_route(tmp_path, lid, num_segments=1)
        store = _make_store(tmp_path)
        with _xattrs({f"{lid}--0": b"1" for lid in lids}):
            protected = sm.preserved_routes(store)
        assert protected == set(lids[2:])

    def test_only_value_one_counts(self, tmp_path):
        """openpilot's deleter compares the value to b"1"; anything else
        protects nothing and does not use up one of the five slots."""
        lids = [_lid(n) for n in range(1, 8)]
        for lid in lids:
            _make_route(tmp_path, lid, num_segments=1)
        store = _make_store(tmp_path)
        values = {f"{lid}--0": b"1" for lid in lids}
        values[f"{lids[-1]}--0"] = b"0"
        values[f"{lids[-2]}--0"] = b""
        with _xattrs(values):
            protected = sm.preserved_routes(store)
        assert protected == set(lids[:5])

    def test_segments_counted_newest_first_within_and_across_routes(self, tmp_path):
        """Five taps on one recent route use up all five slots: an older
        tapped route is not protected."""
        old, recent = _lid(1), _lid(2)
        _make_route(tmp_path, old, num_segments=2)
        _make_route(tmp_path, recent, num_segments=6)
        store = _make_store(tmp_path)
        values = {f"{old}--1": b"1"}
        values.update({f"{recent}--{n}": b"1" for n in range(1, 6)})
        with _xattrs(values):
            protected = sm.preserved_routes(store)
        assert protected == {recent}

    def test_segment_number_compared_numerically(self, tmp_path):
        """Segment 10 is newer than segment 9: the walk must not sort the
        numbers as strings."""
        a, b = _lid(1), _lid(2)
        _make_route(tmp_path, a, num_segments=1)
        _make_route(tmp_path, b, num_segments=11)
        store = _make_store(tmp_path)
        # Route b: segments 2..10 tapped (9 taps); newest five are 6..10.
        values = {f"{b}--{n}": b"1" for n in range(2, 11)}
        values[f"{a}--0"] = b"1"
        with _xattrs(values):
            assert sm.preserved_routes(store) == {b}

    def test_no_xattrs_means_nothing_protected(self, tmp_path):
        _make_route(tmp_path, _lid(1))
        store = _make_store(tmp_path)
        with _xattrs({}):
            assert sm.preserved_routes(store) == set()

    def test_read_preserve_xattr_missing_attr_is_none(self, tmp_path):
        d = tmp_path / "seg"
        d.mkdir()
        assert sm._read_preserve_xattr(str(d)) is None
        assert sm._read_preserve_xattr(str(tmp_path / "missing")) is None

    def test_read_preserve_xattr_returns_value(self, tmp_path):
        d = tmp_path / "seg"
        d.mkdir()
        try:
            os.setxattr(str(d), b"user.preserve", b"1")
        except (OSError, AttributeError):
            pytest.skip("user.* xattrs not supported here")
        assert sm._read_preserve_xattr(str(d)) == b"1"


# ─── Phases use the protected set ────────────────────────────────────

class TestPhasesFollowOpenpilotRule:
    def test_old_tapped_route_is_an_ordinary_phase1_candidate(self, tmp_path, no_caches):
        """Six tapped routes under low storage: the oldest falls outside the
        newest five and is reclaimed; the five newest survive."""
        lids = [_lid(n) for n in range(1, 7)]
        for lid in lids:
            _make_route(tmp_path, lid)
        store = _make_store(tmp_path)
        with _fake_free(5 * GB), _xattrs({f"{lid}--1": b"1" for lid in lids}):
            result = sm.run_cleanup(store)
        deleted = {d["route"]: d["reason"] for d in result["deleted"]}
        assert deleted == {lids[0]: "low_storage"}
        for lid in lids[1:]:
            assert lid in store._raw

    def test_protected_route_skipped_in_recycle_bin_reclaim(self, tmp_path, no_caches):
        lid = _lid(5)
        _make_route(tmp_path, lid)
        store = _make_store(tmp_path, hidden={lid: time.time() - 2 * 86400})
        with _fake_free(5 * GB), _xattrs({f"{lid}--1": b"1"}):
            result = sm.run_cleanup(store)
        assert result["deleted"] == []
        assert (tmp_path / f"{lid}--0").exists()

    def test_unprotected_tapped_route_reclaimed_from_recycle_bin(self, tmp_path, no_caches):
        """A tapped route in the bin, pushed out of the newest five by
        later taps, is reclaimed like any other bin entry."""
        binned = _lid(1)
        newer = [_lid(n) for n in range(2, 7)]
        for lid in [binned] + newer:
            _make_route(tmp_path, lid, num_segments=1)
        store = _make_store(tmp_path, hidden={binned: time.time() - 2 * 86400})
        values = {f"{lid}--0": b"1" for lid in [binned] + newer}
        with _fake_free(5 * GB), _xattrs(values):
            result = sm.run_cleanup(store)
        assert {"route": binned, "reason": "recycled_low_storage",
                "recycled_reason": "deleted"} in result["deleted"]
        assert all(lid in store._raw for lid in newer)

    def test_protected_stub_not_purged_in_phase0b(self, tmp_path, no_caches):
        lid = _lid(1)
        _make_route(tmp_path, lid, num_segments=1)
        store = _make_store(tmp_path)
        _age(tmp_path, lid, 8 * 86400)
        with _fake_free(50 * GB), _xattrs({f"{lid}--0": b"1"}):
            result = sm.run_cleanup(store)
        assert result["deleted"] == []
        assert lid in store._raw

    def test_unprotected_tapped_stub_purged_in_phase0b(self, tmp_path, no_caches):
        stub = _lid(1)
        _make_route(tmp_path, stub, num_segments=1)
        newer = [_lid(n) for n in range(2, 7)]
        for lid in newer:
            _make_route(tmp_path, lid, num_segments=2)
        store = _make_store(tmp_path)
        _age(tmp_path, stub, 8 * 86400)
        values = {f"{lid}--1": b"1" for lid in newer}
        values[f"{stub}--0"] = b"1"
        with _fake_free(50 * GB), _xattrs(values):
            result = sm.run_cleanup(store)
        assert [d["route"] for d in result["deleted"]] == [stub]
        assert result["deleted"][0]["reason"] == "stub_expired"

    def test_phase0_purges_expired_recycled_route_even_if_protected(self, tmp_path, no_caches):
        """The user deleted it; the 7-day TTL wins over the xattr."""
        lid = _lid(1)
        _make_route(tmp_path, lid)
        store = _make_store(tmp_path, hidden={lid: time.time() - 8 * 86400})
        with _fake_free(50 * GB), _xattrs({f"{lid}--0": b"1"}):
            result = sm.run_cleanup(store)
        assert [d["reason"] for d in result["deleted"]] == ["recycled_expired"]
        assert lid not in store._raw

    def test_protected_saved_route_skipped_in_emergency(self, tmp_path, no_caches):
        tapped, saved = _lid(1), _lid(2)
        _make_route(tmp_path, tapped)
        _make_route(tmp_path, saved)
        store = _make_store(tmp_path, preserved=[tapped, saved])
        with _fake_free(5 * GB), _xattrs({f"{tapped}--0": b"1"}):
            result = sm.run_cleanup(store)
        assert [d["route"] for d in result["deleted"]] == [saved]
        assert result["deleted"][0]["reason"] == "emergency"
        assert tapped in store._raw

    def test_unprotected_saved_route_deleted_in_emergency(self, tmp_path, no_caches):
        saved = _lid(1)
        newer = [_lid(n) for n in range(2, 7)]
        _make_route(tmp_path, saved)
        for lid in newer:
            _make_route(tmp_path, lid, num_segments=1)
        store = _make_store(tmp_path, preserved=[saved] + newer)
        values = {f"{lid}--0": b"1" for lid in newer}
        values[f"{saved}--0"] = b"1"
        with _fake_free(5 * GB), _xattrs(values):
            result = sm.run_cleanup(store)
        assert [d["route"] for d in result["deleted"]] == [saved]

    def test_xattrs_not_read_when_no_phase_needs_them(self, tmp_path, no_caches):
        """Plenty of space and no aged stubs: the segment walk is skipped."""
        _make_route(tmp_path, _lid(1))
        _make_route(tmp_path, _lid(2), num_segments=1)  # fresh stub
        store = _make_store(tmp_path)
        with _fake_free(50 * GB), _xattrs({}) as read:
            sm.run_cleanup(store)
        read.assert_not_called()

    def test_xattrs_read_once_per_pass(self, tmp_path, no_caches):
        """Low storage drives phases 1a, 1 and 2, and nothing can be deleted,
        so the invalid stub is a candidate in both 1a and 1. Every segment of
        every route, the saved one included, is still read exactly once."""
        stub, normal, saved = _lid(1), _lid(2), _lid(3)
        _make_route(tmp_path, stub, num_segments=1)
        _make_route(tmp_path, normal)
        _make_route(tmp_path, saved)
        store = _make_store(tmp_path, preserved=[saved])
        with _fake_free(5 * GB), _xattrs({}) as read, \
             patch("storage_management.shutil.rmtree"):
            result = sm.run_cleanup(store)
        assert result["deleted"] == []
        read_dirs = sorted(os.path.basename(str(c.args[0])) for c in read.call_args_list)
        assert read_dirs == sorted(p.name for p in tmp_path.glob("0*--*--*"))


# ─── Driving state ───────────────────────────────────────────────────

@pytest.fixture
def caches(tmp_path):
    """Real cache dirs plus spies on the sweep helpers."""
    cache = tmp_path / "cache"
    hls = cache / "qcamera_hls"
    for name, age in (("old", 600), ("new", 0)):
        d = hls / name
        d.mkdir(parents=True)
        t = time.time() - age
        os.utime(d, (t, t))
    with patch("config.COD_CACHE_DIR", str(cache)), \
         patch("config.COD_HUD_CACHE_DIR", str(tmp_path / "hud")), \
         patch("handlers.screenshots.SCREENSHOTS_DIR", str(tmp_path / "shots")), \
         patch.object(sm, "_cleanup_screenshots") as shots, \
         patch.object(sm, "_cleanup_hud_cache") as hud, \
         patch.object(sm, "_cleanup_media_cache") as media, \
         patch.object(sm, "_cleanup_json_cache") as json_cache:
        yield {"hls": hls, "spies": (shots, hud, media, json_cache)}


class TestDrivingState:
    def test_cache_sweeps_skipped_onroad(self, tmp_path, caches):
        _make_route(tmp_path, _lid(1))
        store = _make_store(tmp_path)
        with _fake_free(50 * GB), _onroad(True):
            sm.run_cleanup(store)
        for spy in caches["spies"]:
            spy.assert_not_called()
        assert (caches["hls"] / "old").exists()
        assert (caches["hls"] / "new").exists()

    def test_cache_sweeps_run_offroad(self, tmp_path, caches):
        _make_route(tmp_path, _lid(1))
        store = _make_store(tmp_path)
        with _fake_free(50 * GB), _onroad(False):
            sm.run_cleanup(store)
        shots, hud, media, json_cache = caches["spies"]
        shots.assert_called_once()
        hud.assert_called_once()
        media.assert_called_once()
        assert json_cache.call_count == 2
        assert not (caches["hls"] / "old").exists()
        assert (caches["hls"] / "new").exists()

    def test_route_reclaim_runs_onroad_and_spares_the_recording(self, tmp_path, no_caches):
        """Low storage while driving: finished routes are reclaimed, the
        route being written is not."""
        done, live = _lid(1), _lid(2)
        _make_route(tmp_path, done)
        _make_route(tmp_path, live)  # fresh loggerd files
        store = _make_store(tmp_path)
        _age(tmp_path, done, 3600)
        with _fake_free(5 * GB), _onroad(True), _xattrs({}):
            result = sm.run_cleanup(store)
        assert [d["route"] for d in result["deleted"]] == [done]
        assert live in store._raw
        assert (tmp_path / f"{live}--0").exists()

    def test_phase0_runs_onroad(self, tmp_path, no_caches):
        lid = _lid(1)
        _make_route(tmp_path, lid)
        store = _make_store(tmp_path, hidden={lid: time.time() - 8 * 86400})
        _age(tmp_path, lid, 8 * 86400)
        with _fake_free(50 * GB), _onroad(True):
            result = sm.run_cleanup(store)
        assert [d["reason"] for d in result["deleted"]] == ["recycled_expired"]
