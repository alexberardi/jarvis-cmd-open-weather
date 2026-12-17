"""The board tiles: the declaration passes the SDK's check, and tile_data builds the tiles."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from jarvis_command_sdk.board_tiles import tile_data_to_dict

_PATH = Path(__file__).resolve().parents[1] / "commands" / "get_weather" / "command.py"
_spec = importlib.util.spec_from_file_location("openweather_command", _PATH)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def _resp(payload) -> MagicMock:
    r = MagicMock()
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


GEO = [{"name": "Portland", "lat": 45.52, "lon": -122.68, "country": "US", "state": "Oregon"}]
NOW = {
    "current": {"temp": 46.6, "weather": [{"id": 500, "description": "light rain", "icon": "10d"}]},
    "daily": [{"temp": {"max": 50.5, "min": 37.8}}],
}
HOURLY = {"hourly": [
    {"dt": 1797361200, "temp": 41.5, "feels_like": 37.0},
    {"dt": 1797364800, "temp": 40.2, "feels_like": 35.9},
    {"dt": 1797368400, "temp": None, "feels_like": 35.1},
]}
SECRETS = {"OPENWEATHER_API_KEY": "test-key"}


@pytest.fixture
def cmd():
    with patch("jarvis_command_sdk.JarvisStorage") as storage:
        storage.return_value.get_secret.side_effect = lambda k, *a: SECRETS.get(k)
        yield mod.OpenWeatherCommand()


def test_the_declaration_passes_the_sdk_check(cmd):
    tiles = cmd.get_board_tiles()
    assert list(tiles) == ["now", "next24"]
    assert tiles["now"].shape == "value"
    assert tiles["next24"].shape == "chart"
    assert cmd.get_tile_preview(tiles["now"])["value"] == "47°"
    assert cmd.get_tile_preview(tiles["next24"])["series"][1]["label"] == "Feels like"


def test_the_now_tile(cmd):
    with patch.object(mod.httpx, "get", side_effect=[_resp(GEO), _resp(NOW)]) as get:
        tile = cmd.tile_data("now", {"location": "Portland,OR,US"}, MagicMock())
    assert get.call_args_list[0].kwargs["params"]["q"] == "Portland,OR,US"
    assert get.call_args_list[1].kwargs["params"]["units"] == "imperial"
    assert (tile.value, tile.label, tile.icon, tile.detail) == ("47°", "Light rain", "weather-rainy", "H 51 · L 38 · Portland")
    assert tile_data_to_dict(cmd.get_board_tiles()["now"], tile, cmd.command_name, set())["value"] == "47°"


def test_the_next24_chart_in_celsius(cmd):
    # No location param: the tile uses the package's default location.
    with patch.dict(SECRETS, OPENWEATHER_UNITS="metric", OPENWEATHER_LOCATION="Portland,OR,US"), \
            patch.object(mod.httpx, "get", side_effect=[_resp(GEO), _resp(HOURLY)]) as get:
        tile = cmd.tile_data("next24", {}, MagicMock())
    assert get.call_args_list[0].kwargs["params"]["q"] == "Portland,OR,US"
    d = tile_data_to_dict(cmd.get_board_tiles()["next24"], tile, cmd.command_name, set())
    assert d["kind"] == "line" and d["unit"] == "°C"
    assert d["series"][0] == {"label": "Temperature",
                              "points": [[1797361200000, 41.5], [1797364800000, 40.2], [1797368400000, None]]}


def test_no_api_key_is_the_tiles_error(cmd):
    with patch.dict(SECRETS, clear=True), pytest.raises(ValueError, match="API key"):
        cmd.tile_data("now", {"location": "Portland"}, MagicMock())


def test_an_api_failure_is_the_tiles_error(cmd):
    bad = MagicMock()
    bad.raise_for_status.side_effect = httpx.HTTPStatusError("401", request=MagicMock(), response=MagicMock())
    with patch.object(mod.httpx, "get", return_value=bad), pytest.raises(httpx.HTTPStatusError):
        cmd.tile_data("now", {"location": "Portland"}, MagicMock())


def test_an_unknown_place_is_the_tiles_error(cmd):
    with patch.object(mod.httpx, "get", return_value=_resp([])), pytest.raises(ValueError, match="Couldn't find"):
        cmd.tile_data("now", {"location": "Nowhereville"}, MagicMock())


@pytest.mark.parametrize("cid,day,icon", [
    (211, True, "weather-lightning-rainy"), (301, True, "weather-rainy"), (502, True, "weather-pouring"),
    (511, True, "weather-snowy-rainy"), (601, True, "weather-snowy"), (741, True, "weather-fog"),
    (800, True, "weather-sunny"), (800, False, "weather-night"), (802, False, "weather-night-partly-cloudy"),
    (804, True, "weather-cloudy"),
])
def test_icons(cid, day, icon):
    assert mod._owm_icon(cid, day) == icon
