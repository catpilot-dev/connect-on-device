"""Dashboard Curve Comfort tile: /v1/params reads and writes speedlimitd's MapdCurveTargetLatAccel."""
import pytest

KEY = "MapdCurveTargetLatAccel"


@pytest.fixture
def param_file(tmp_path, monkeypatch):
    monkeypatch.setattr("handler_helpers.PLUGINS_RUNTIME_DIR", str(tmp_path / "rt"))
    data = tmp_path / "rt" / "speedlimitd" / "data"
    data.mkdir(parents=True)
    return data / KEY


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,shown", [
    (None, "0"), ("", "0"), ("0", "0"), ("1.5", "1.5"), ("2", "2.0"), ("2.0\n", "2.0"),
    ("2.7", None), ("junk", None), ("nan", None),     # not one of the tile's options: the tile must not claim one
])
async def test_get_maps_the_file_to_a_tile_option(client, param_file, stored, shown):
    if stored is not None:
        param_file.write_text(stored)
    body = await (await (await client).get("/v1/params")).json()
    assert body[KEY] == shown
    assert "LongitudinalPersonality" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["0", "1.5", "2.0"])
async def test_set_writes_the_plugin_param(client, param_file, value):
    resp = await (await client).post("/v1/params", json={"key": KEY, "value": value})
    assert resp.status == 200
    assert param_file.read_text() == value


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["1", "2.5", "3.0", "-1", "fast", None, 2, [1], True])
async def test_set_refuses_anything_that_is_not_an_option(client, param_file, value):
    param_file.write_text("1.5")
    resp = await (await client).post("/v1/params", json={"key": KEY, "value": value})
    assert resp.status == 400
    assert param_file.read_text() == "1.5"


@pytest.mark.asyncio
async def test_without_speedlimitd_nothing_is_offered_or_created(client, tmp_path, monkeypatch):
    monkeypatch.setattr("handler_helpers.PLUGINS_RUNTIME_DIR", str(tmp_path / "none"))
    c = await client
    assert KEY not in await (await c.get("/v1/params")).json()
    assert (await c.post("/v1/params", json={"key": KEY, "value": "1.5"})).status == 404
    assert not (tmp_path / "none").exists()


@pytest.mark.asyncio
async def test_speed_offset_is_gone(client, param_file):
    resp = await (await client).post("/v1/params", json={"key": "MapdSpeedLimitOffsetPercent", "value": "10"})
    assert resp.status == 400
