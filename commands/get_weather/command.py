import datetime
import math
import httpx
from typing import List

try:
    from jarvis_log_client import JarvisLogger
except ImportError:
    import logging

    class JarvisLogger:  # noqa: E303
        def __init__(self, **kw: str) -> None:
            self._log = logging.getLogger(kw.get("service", __name__))
        def info(self, msg: str, **kw: object) -> None: self._log.info(msg)
        def warning(self, msg: str, **kw: object) -> None: self._log.warning(msg)
        def error(self, msg: str, **kw: object) -> None: self._log.error(msg)
        def debug(self, msg: str, **kw: object) -> None: self._log.debug(msg)

from jarvis_command_sdk import (
    CommandAntipattern,
    CommandExample,
    CommandResponse,
    FastPathPattern,
    IJarvisCommand,
    IJarvisParameter,
    JarvisParameter,
    IJarvisSecret,
    JarvisSecret,
    PreRouteResult,
    RequestInformation,
)

# Secrets arrive via the SDK's execute() wrapper — see run() below.

# Board tiles came with SDK 0.25.0; on an older node the command works and offers no tile.
try:
    from jarvis_command_sdk import BoardTile, ValueTile
except ImportError:  # pragma: no cover - older SDK
    BoardTile = ValueTile = None

# Chart tiles came with SDK 0.30.0; an older node offers only the "now" tile.
try:
    from jarvis_command_sdk import ChartSeries, ChartTile
except ImportError:  # pragma: no cover - older SDK
    ChartSeries = ChartTile = None

try:
    from utils.date_util import extract_dates_from_datetimes, extract_date_from_datetime
except ImportError:
    def extract_date_from_datetime(datetime_value: str) -> str | None:
        if not datetime_value:
            return None
        try:
            if len(datetime_value) == 10 and datetime_value.count("-") == 2:
                return datetime_value
            if "T" in datetime_value:
                return datetime_value.split("T")[0]
            if len(datetime_value) >= 10:
                return datetime_value[:10]
            return None
        except (ValueError, TypeError, IndexError):
            return None

    def extract_dates_from_datetimes(datetime_array: list) -> list:
        if not datetime_array:
            return []
        return [d for dt in datetime_array if (d := extract_date_from_datetime(dt))]

try:
    from scripts.text_to_speech import speak
except ImportError:
    def speak(message: str) -> None:
        pass

try:
    from constants.relative_date_keys import RelativeDateKeys
except ImportError:
    class RelativeDateKeys:  # noqa: E303
        TODAY = "today"
        TOMORROW = "tomorrow"
        DAY_AFTER_TOMORROW = "day_after_tomorrow"
        THIS_WEEKEND = "this_weekend"

# Resolve a day-offset into the ISO datetime string the command's run()
# expects (CC normally does this for the LLM path via date_context; the
# fast-path has to do it itself).
try:
    from utils.date_util import get_example_date_with_offset
except ImportError:
    def get_example_date_with_offset(offset: int = 0, user_timezone: str | None = None) -> str:
        from datetime import datetime, timedelta, timezone
        target = (datetime.now(timezone.utc) + timedelta(days=offset)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return target.strftime("%Y-%m-%dT%H:%M:%SZ")

logger = JarvisLogger(service="jarvis-node")


_UNIT_SYMBOLS: dict[str, str] = {
    "imperial": "°F",
    "metric": "°C",
    "kelvin": "K",
}


def _summarize_minutely(minutely: list[dict]) -> str:
    """Compact natural-language summary of the next ~hour of precipitation.

    OpenWeather One Call 3.0 returns 60 entries at 1-minute resolution.
    Returns "" if the block is missing.
    """
    if not minutely:
        return ""
    window = minutely[:60]
    start_idx: int | None = None
    for i, entry in enumerate(window):
        if (entry.get("precipitation") or 0) > 0:
            start_idx = i
            break
    if start_idx is None:
        return "No precipitation expected in the next hour."
    intensity = window[start_idx].get("precipitation", 0) or 0
    if start_idx == 0:
        return f"Precipitation now (~{intensity:.2f} mm/h)."
    return f"Precipitation expected in ~{start_idx} min (~{intensity:.2f} mm/h)."


def _summarize_hourly(
    hourly: list[dict], unit_symbol: str, hours: int = 12
) -> list[dict]:
    """Compact next-N-hours snapshots from OpenWeather hourly block."""
    if not hourly:
        return []
    out: list[dict] = []
    for entry in hourly[:hours]:
        try:
            dt = datetime.datetime.fromtimestamp(entry["dt"])
            label = dt.strftime("%-I%p").lower()
        except (KeyError, ValueError, TypeError, OSError):
            label = "?"
        weather = entry.get("weather") or [{}]
        out.append({
            "time": label,
            "temp": round(entry.get("temp", 0)),
            "unit": unit_symbol,
            "precip_chance": int((entry.get("pop") or 0) * 100),
            "description": weather[0].get("description", "unknown"),
        })
    return out


def _owm_icon(condition_id: int, is_day: bool = True) -> str:
    """A MaterialCommunityIcons name for an OpenWeather condition id, for the board tile."""
    if 200 <= condition_id < 300:
        return "weather-lightning-rainy"
    if condition_id in (502, 503, 504, 522, 531):
        return "weather-pouring"
    if condition_id in (511, 611, 612, 613, 615, 616):
        return "weather-snowy-rainy"
    if 300 <= condition_id < 600:
        return "weather-rainy"
    if 600 <= condition_id < 700:
        return "weather-snowy"
    if 700 <= condition_id < 800:
        return "weather-fog"
    if condition_id == 800:
        return "weather-sunny" if is_day else "weather-night"
    if condition_id in (801, 802):
        return "weather-partly-cloudy" if is_day else "weather-night-partly-cloudy"
    return "weather-cloudy"


def _sample_chart():
    """The store's sample for the "next24" tile: a raw December day, from a fixed date."""
    start = datetime.datetime(2026, 12, 16, 12, tzinfo=datetime.timezone.utc)
    hours = [start + datetime.timedelta(hours=h) for h in range(24)]
    temp = [round(38.6 + 7.3 * math.sin((h - 4) / 24 * 2 * math.pi), 1) for h in range(24)]
    return ChartTile(kind="line", unit="°F", series=[
        ChartSeries("Temperature", list(zip(hours, temp))),
        ChartSeries("Feels like", [(t, round(v - 5.8 + 1.4 * math.cos(i / 3), 1)) for i, (t, v) in enumerate(zip(hours, temp))]),
    ])


class OpenWeatherCommand(IJarvisCommand):

    @property
    def command_name(self) -> str:
        return "get_weather"

    @property
    def keywords(self) -> List[str]:
        return ["weather", "forecast", "temperature", "rain", "snow", "wind", "conditions", "hot", "cold", "sunny", "cloudy", "metric units", "imperial units"]

    @property
    def description(self) -> str:
        return (
            "Weather: current conditions, hourly forecast (next 12 hours), "
            "minutely precipitation (next hour), and daily forecast (up to 8 days). "
            "For sub-day questions ('rain in the next hour', 'this afternoon', "
            "'tonight', 'soon'), pass resolved_datetimes=['today'] — the response "
            "already contains next_hour_precip and next_12_hours fields. "
            "For time queries use get_current_time."
        )

    def generate_prompt_examples(self) -> List[CommandExample]:
        """Generate concise example utterances with expected parameters using date keys.

        IMPORTANT: The primary example uses "What's the weather in [CITY]?" pattern
        to reinforce city extraction (the model has confused this with query parameter).
        """
        return [
            CommandExample(
                voice_command="What's the weather in Chicago?",
                expected_parameters={"city": "Chicago", "resolved_datetimes": [RelativeDateKeys.TODAY]},
                is_primary=True
            ),
            CommandExample(
                voice_command="What's the weather like?",
                expected_parameters={"resolved_datetimes": [RelativeDateKeys.TODAY]}
            ),
            CommandExample(
                voice_command="How's the weather in New York today?",
                expected_parameters={"city": "New York", "resolved_datetimes": [RelativeDateKeys.TODAY]}
            ),
            CommandExample(
                voice_command="What's the forecast for Los Angeles tomorrow?",
                expected_parameters={"city": "Los Angeles", "resolved_datetimes": [RelativeDateKeys.TOMORROW]}
            ),
            CommandExample(
                voice_command="What's the weather like in metric units?",
                expected_parameters={"unit_system": "metric", "resolved_datetimes": [RelativeDateKeys.TODAY]}
            ),
        ]

    def generate_adapter_examples(self) -> List[CommandExample]:
        """Generate varied examples for adapter training."""
        examples = [
            ("What's the weather like?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, True),
            ("What's the weather?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("How's the weather?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Weather report", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("What's the forecast?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Tell me the weather", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Do I need an umbrella?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("What's the weather in Miami?", {"city": "Miami", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("How's the weather in Seattle?", {"city": "Seattle", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Weather in Denver", {"city": "Denver", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Weather in Chicago", {"city": "Chicago", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("What's the forecast for Boston?", {"city": "Boston", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Temperature in Phoenix", {"city": "Phoenix", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Is it raining in Portland?", {"city": "Portland", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("How hot is it in Dallas?", {"city": "Dallas", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("What's the weather today?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("How's the weather in New York today?", {"city": "New York", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Current weather in Austin", {"city": "Austin", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("What's the forecast for Los Angeles tomorrow?", {"city": "Los Angeles", "resolved_datetimes": [RelativeDateKeys.TOMORROW]}, False),
            ("Weather in Denver tomorrow", {"city": "Denver", "resolved_datetimes": [RelativeDateKeys.TOMORROW]}, False),
            ("Will it rain tomorrow?", {"resolved_datetimes": [RelativeDateKeys.TOMORROW]}, False),
            ("Weather forecast for Chicago on the day after tomorrow", {"city": "Chicago", "resolved_datetimes": [RelativeDateKeys.DAY_AFTER_TOMORROW]}, False),
            ("What's the weather the day after tomorrow?", {"resolved_datetimes": [RelativeDateKeys.DAY_AFTER_TOMORROW]}, False),
            ("Forecast for San Diego the day after tomorrow", {"city": "San Diego", "resolved_datetimes": [RelativeDateKeys.DAY_AFTER_TOMORROW]}, False),
            ("What's the weather this weekend?", {"resolved_datetimes": [RelativeDateKeys.THIS_WEEKEND]}, False),
            ("Weekend forecast for Seattle", {"city": "Seattle", "resolved_datetimes": [RelativeDateKeys.THIS_WEEKEND]}, False),
            ("What's the weather in metric units?", {"unit_system": "metric", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Give me the weather in imperial units", {"unit_system": "imperial", "resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Is it raining?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Should I bring an umbrella?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
            ("Is it cold outside?", {"resolved_datetimes": [RelativeDateKeys.TODAY]}, False),
        ]
        return [
            CommandExample(voice_command=voice, expected_parameters=params, is_primary=is_primary)
            for voice, params, is_primary in examples
        ]

    @property
    def parameters(self) -> List[IJarvisParameter]:
        return [
            JarvisParameter("city", "string", required=False, default=None, description="City name. Omit for default location."),
            JarvisParameter(
                "resolved_datetimes", "array<datetime>", required=True,
                description=(
                    "Day-level date keys ONLY: 'today','tomorrow','this_weekend', etc. "
                    "(max 8 days). For sub-day questions ('next hour', 'this afternoon', "
                    "'tonight', 'soon'), pass ['today'] — the response carries hourly + "
                    "minutely data. Default 'today'."
                ),
            ),
        ]

    @property
    def associated_service(self) -> str:
        return "OpenWeather"

    @property
    def setup_guide(self) -> str | None:
        return (
            "## Getting Your API Key\n\n"
            "1. Go to [openweathermap.org](https://openweathermap.org) and create a free account\n"
            "2. After signing in, click your profile icon (top right) → **My API Keys**\n"
            "3. Your default key is shown, or click **Generate** to create a new one\n"
            "4. Copy the key and paste it into the **API Key** field above\n\n"
            "The free tier includes **1,000 calls/day** — more than enough for personal use.\n\n"
            "## Optional Settings\n\n"
            "- **Units**: Set to `imperial` (°F), `metric` (°C), or `kelvin`\n"
            "- **Default Location**: Format: `City,State,Country` (e.g., `Miami,FL,US`). "
            "If left blank, your location is detected automatically.\n"
        )

    @property
    def required_secrets(self) -> List[IJarvisSecret]:
        return [
            JarvisSecret("OPENWEATHER_API_KEY", "Open Weather API Key", "integration", "string", friendly_name="API Key"),
            JarvisSecret("OPENWEATHER_UNITS", "Imperial, Metric, or Kelvin", "integration", "string", is_sensitive=False, friendly_name="Units"),
            JarvisSecret("OPENWEATHER_LOCATION", "city,state_code,country_code, ie Miami,FL,US. If omitted and no location is found in the command, location will be retrieved from ip-api.com", "integration", "string", is_sensitive=False, friendly_name="Default Location")
        ]

    @property
    def critical_rules(self) -> List[str]:
        return [
            "city param for location (NOT 'query'). This tool has NO 'query' parameter.",
            "For sub-day questions (next hour, this afternoon, tonight, soon, in a bit), pass resolved_datetimes=['today']. The response includes next_hour_precip and next_12_hours — read those fields instead of inventing date keys.",
            "NEVER invent date keys like 'next_hour', 'next_15_minutes', 'in_3_hours'. Use canonical keys only: today, tomorrow, this_weekend, etc.",
            "Not for time queries—use get_current_time.",
        ]

    @property
    def antipatterns(self) -> List[CommandAntipattern]:
        return [
            CommandAntipattern(
                command_name="get_current_time",
                description="Time queries ('What time is it in [location]?', 'Current time in Dubai'), time zones. Use get_current_time for all time-related queries."
            ),
            CommandAntipattern(
                command_name="search_web",
                description="Sunrise/sunset times, non-weather facts, current events."
            )
        ]

    # ------------------------------------------------------------------
    # Fast-path patterns — bypass the LLM for common day-level current-
    # weather queries. Sub-day phrasings ('next hour', 'tonight') still
    # go through the LLM because date-key resolution is involved; this
    # path only claims the simple shapes.
    # ------------------------------------------------------------------
    @property
    def fast_path_patterns(self) -> List[FastPathPattern]:
        return [
            FastPathPattern(
                id="get_weather.in_location",
                description="Bypass LLM for 'weather/forecast/temperature in <city>'",
                example="what's the weather in San Francisco",
                regex=r"\b(?:what(?:'?s|\s+is)?\s+the\s+)?(?:weather|forecast|temperature|temp)\s+in\s+(?P<location>[a-zA-Z][a-zA-Z\s]+?)\s*[?.!]*$",
                handler="_fp_weather_in_location",
            ),
            FastPathPattern(
                id="get_weather.current",
                description="Bypass LLM for current local weather ('what's the weather', 'is it raining')",
                example="what's the weather",
                regex=r"^\s*(?:what(?:'?s|\s+is)?\s+the\s+(?:weather|forecast|temperature|temp)(?:\s+(?:today|like|outside))?|weather(?:\s+today)?|is\s+it\s+rain(?:ing)?(?:\s+today)?|is\s+it\s+(?:hot|cold|sunny|cloudy|snowing)(?:\s+outside)?)\s*[?.!]*$",
                handler="_fp_weather_current",
            ),
            FastPathPattern(
                id="get_weather.tomorrow",
                description="Bypass LLM for tomorrow's local weather",
                example="what's the weather tomorrow",
                regex=r"^\s*(?:what(?:'?s|\s+is)?\s+the\s+)?(?:weather|forecast|temperature|temp)\s+tomorrow\s*[?.!]*$",
                handler="_fp_weather_tomorrow",
            ),
        ]

    def _fp_weather_in_location(self, match, voice_command: str) -> PreRouteResult | None:
        location = match.group("location").strip()
        if not location:
            return None
        return PreRouteResult(arguments={
            "city": location,
            "resolved_datetimes": [get_example_date_with_offset(0)],
        })

    def _fp_weather_current(self, match, voice_command: str) -> PreRouteResult | None:
        return PreRouteResult(arguments={
            "resolved_datetimes": [get_example_date_with_offset(0)],
        })

    def _fp_weather_tomorrow(self, match, voice_command: str) -> PreRouteResult | None:
        return PreRouteResult(arguments={
            "resolved_datetimes": [get_example_date_with_offset(1)],
        })

    @property
    def board_tiles(self) -> list:
        if BoardTile is None:
            return []
        location = JarvisParameter(
            "location", "string", required=False, default=None,
            description="A city (e.g. Miami,FL,US); empty uses the default location",
        )
        # The store's sample (SDK 0.26.0); an older SDK's BoardTile has no preview.
        preview = {}
        if "preview" in getattr(BoardTile, "__dataclass_fields__", {}):
            preview["preview"] = ValueTile(
                value="47°", label="Light rain", icon="weather-rainy", detail="H 51 · L 38 · Portland",
            )
        tiles = [
            BoardTile(
                id="now",
                title="Weather",
                shape="value",
                description="The temperature and conditions now, with today's high and low",
                params=[location],
                refresh_seconds=1800,
                **preview,
            ),
        ]
        if ChartTile is not None:
            tiles.append(BoardTile(
                id="next24",
                title="Next 24 hours",
                shape="chart",
                description="The temperature and what it feels like, hour by hour, for the next day",
                sizes=["wide", "large"],
                params=[location],
                refresh_seconds=3600,
                preview=_sample_chart(),
            ))
        return tiles

    def _tile_onecall(self, params: dict) -> tuple[dict, str, str]:
        """One Call data for a tile's place: (data, unit system, place name)."""
        from jarvis_command_sdk import JarvisStorage

        storage = JarvisStorage(self.command_name)
        api_key = storage.get_secret("OPENWEATHER_API_KEY")
        if not api_key:
            raise ValueError("No OpenWeather API key: add one in the package's settings")
        city = (params.get("location") or "").strip() or storage.get_secret("OPENWEATHER_LOCATION") or get_current_location()
        if not city:
            raise ValueError("No location: set a default location in the package's settings")
        units = (storage.get_secret("OPENWEATHER_UNITS") or "imperial").lower()
        geo = httpx.get("https://api.openweathermap.org/geo/1.0/direct",
                        params={"q": city, "limit": 1, "appid": api_key}, timeout=10)
        geo.raise_for_status()
        places = geo.json()
        if not places:
            raise ValueError(f"Couldn't find {city!r}")
        place = places[0]
        resp = httpx.get("https://api.openweathermap.org/data/3.0/onecall", params={
            "lat": place["lat"], "lon": place["lon"], "units": units,
            "exclude": "minutely,alerts", "appid": api_key,
        }, timeout=10)
        resp.raise_for_status()
        return resp.json(), units, place.get("name") or city.split(",")[0]

    def tile_data(self, tile_id: str, params: dict, request_info: RequestInformation):
        """The "now" tile (the temperature, the conditions, today's high and low) or the
        "next24" chart (hourly temperature and feels-like)."""
        if tile_id == "next24" and ChartTile is not None:
            data, units, _ = self._tile_onecall(params)
            hourly = (data.get("hourly") or [])[:24]
            times = [datetime.datetime.fromtimestamp(h["dt"], datetime.timezone.utc) for h in hourly]
            series = [
                ChartSeries(label, list(zip(times, [h.get(key) for h in hourly])))
                for label, key in (("Temperature", "temp"), ("Feels like", "feels_like"))
            ]
            return ChartTile(kind="line", unit=_UNIT_SYMBOLS.get(units, "°F"), series=series)
        if tile_id != "now":
            raise ValueError(f"Unknown tile {tile_id!r}")
        data, units, place = self._tile_onecall(params)
        cur = data["current"]
        weather = (cur.get("weather") or [{}])[0]
        today = ((data.get("daily") or [{}])[0]).get("temp") or {}
        # Half up, as a thermometer reads: round() would show 60.5 as 60.
        deg = lambda t: math.floor(t + 0.5)  # noqa: E731
        mark = " K" if units == "kelvin" else "°"
        detail = [f"H {deg(today['max'])} · L {deg(today['min'])}"] if "max" in today and "min" in today else []
        return ValueTile(
            value=f"{deg(cur['temp'])}{mark}",
            label=(weather.get("description") or "unknown").capitalize(),
            icon=_owm_icon(int(weather.get("id") or 804), not str(weather.get("icon", "d")).endswith("n")),
            detail=" · ".join(detail + [place]),
        )

    def run(self, request_info: RequestInformation, *, secrets: dict, **kwargs) -> CommandResponse:
        api_key = secrets.get("OPENWEATHER_API_KEY")
        if not api_key:
            raise Exception("Missing OpenWeather API key. Please set it in your node configuration first.")

        city = kwargs.get("city")
        if city and city.lower() in ("default", "none", "null", "n/a", ""):
            city = None
        logger.debug("Weather command city resolution", city_from_kwargs=city)
        if not city:
            city = secrets.get("OPENWEATHER_LOCATION")
            logger.debug("City from OPENWEATHER_LOCATION secret", city=city)
        if not city:
            city = get_current_location()
            logger.debug("City from ip-api.com fallback", city=city)
        if not city:
            raise Exception("Could not determine location. Set OPENWEATHER_LOCATION in node settings or pass a city parameter.")

        unit_system = (secrets.get("OPENWEATHER_UNITS") or "imperial").lower()
        resolved_datetimes = kwargs.get("resolved_datetimes")

        geocode_url = f"http://api.openweathermap.org/geo/1.0/direct?q={city}&limit=1&appid={api_key}"
        logger.debug("Geocoding city", city=city, url=geocode_url)
        geocode_resp = httpx.get(geocode_url)
        geocode_resp.raise_for_status()
        geocode_data = geocode_resp.json()
        logger.debug("Geocode response", data=str(geocode_data))
        if isinstance(geocode_data, list) and geocode_data and "lat" in geocode_data[0] and "lon" in geocode_data[0]:
            lat = geocode_data[0]["lat"]
            lon = geocode_data[0]["lon"]
        else:
            raise Exception(f"Could not determine location coordinates for '{city}'. Geocode returned: {geocode_data}")

        onecall_url = f"https://api.openweathermap.org/data/3.0/onecall?lat={lat}&lon={lon}&units={unit_system}&appid={api_key}"
        logger.debug("Getting weather data", city=city, lat=lat, lon=lon)

        onecall_response = httpx.get(onecall_url)
        onecall_response.raise_for_status()
        onecall_data = onecall_response.json()

        if "error" in onecall_data:
            error_msg = onecall_data.get("message", "Unknown API error")
            raise Exception(f"OpenWeather API error: {error_msg}")

        if not resolved_datetimes:
            raise Exception("Missing required resolved_datetimes. Use today's date for current weather.")

        if isinstance(resolved_datetimes, list) and len(resolved_datetimes) == 1:
            try:
                today = datetime.datetime.now().date()
                target_date = datetime.datetime.strptime(
                    extract_date_from_datetime(resolved_datetimes[0]), "%Y-%m-%d"
                ).date()
                if target_date == today:
                    if "current" in onecall_data:
                        current = onecall_data["current"]
                        temp = current["temp"]
                        description = current["weather"][0]["description"]
                        humidity = current.get("humidity", "N/A")
                        wind_speed = current.get("wind_speed", "N/A")
                        unit_symbol = _UNIT_SYMBOLS.get(unit_system, "°F")

                        # One Call 3.0 already returns minutely (60min) and
                        # hourly (48h) — surface them so the LLM can answer
                        # short-term questions ("rain in next hour?", "weather
                        # at 5pm?") instead of just narrating current temp.
                        next_hour_precip = _summarize_minutely(
                            onecall_data.get("minutely") or []
                        )
                        next_hours = _summarize_hourly(
                            onecall_data.get("hourly") or [],
                            unit_symbol,
                            hours=12,
                        )

                        ctx = {
                            "city": city,
                            "temperature": temp,
                            "description": description,
                            "humidity": humidity,
                            "wind_speed": wind_speed,
                            "unit_symbol": unit_symbol,
                            "unit_system": unit_system,
                            "weather_type": "current",
                            "next_hour_precip": next_hour_precip,
                            "next_12_hours": next_hours,
                        }
                        # Fast-path callers have no LLM downstream — pre-compose
                        # the spoken sentence. The LLM path keeps its structured
                        # response so it can answer sub-day questions like
                        # "is it going to rain in the next hour?".
                        if request_info.is_pre_routed:
                            # Keep it terse — drop the city when the request
                            # didn't name one (the user already knows their
                            # default location). Cuts ~1-2s of TTS playback.
                            user_specified_city = bool(kwargs.get("city"))
                            if user_specified_city:
                                ctx["message"] = (
                                    f"It's {round(temp)} and "
                                    f"{description} in {city}."
                                )
                            else:
                                ctx["message"] = (
                                    f"It's {round(temp)} and {description}."
                                )
                        return CommandResponse.success_response(context_data=ctx)
            except Exception:
                pass

        target_dates = []
        try:
            if isinstance(resolved_datetimes, list):
                date_strings = extract_dates_from_datetimes(resolved_datetimes)
                for date_str in date_strings:
                    if date_str:
                        target_dates.append(datetime.datetime.strptime(date_str, "%Y-%m-%d").date())
                    else:
                        raise Exception("Invalid datetime format in array. Expected YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS format.")
            else:
                if isinstance(resolved_datetimes, str):
                    date_str = extract_date_from_datetime(resolved_datetimes)
                    if date_str:
                        target_dates.append(datetime.datetime.strptime(date_str, "%Y-%m-%d").date())
                    else:
                        raise Exception("Invalid datetime format. Expected YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS format.")
                else:
                    raise Exception("Invalid datetimes parameter type. Expected string or list of strings.")
        except ValueError:
            raise Exception("Invalid datetime format. Expected YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS format.")

        logger.debug("Looking for weather on dates", dates=str(target_dates))

        if "daily" in onecall_data:
            target_forecasts = []
            logger.debug("Searching for matching forecast dates")
            for day in onecall_data["daily"]:
                day_date = datetime.datetime.fromtimestamp(day["dt"]).date()
                if day_date in target_dates:
                    target_forecasts.append(day)
                    logger.debug("Found forecast match", date=str(day_date))

            if target_forecasts:
                forecast_summaries = []
                all_forecast_data = []

                for target_forecast in target_forecasts:
                    forecast_date = datetime.datetime.fromtimestamp(target_forecast["dt"]).date()
                    formatted_date = forecast_date.strftime("%A, %B %d")

                    high_temp = target_forecast["temp"]["max"]
                    low_temp = target_forecast["temp"]["min"]
                    description = target_forecast["weather"][0]["description"]
                    pop = target_forecast.get("pop", 0)

                    date_summary = f"{formatted_date}: High {round(high_temp)}°, Low {round(low_temp)}° with {description}"
                    if pop > 0:
                        date_summary += f" ({int(pop * 100)}% chance of rain)"

                    forecast_summaries.append(date_summary)
                    all_forecast_data.append({
                        "date": formatted_date,
                        "high_temp": high_temp,
                        "low_temp": low_temp,
                        "description": description,
                        "pop": pop
                    })

                full_forecast_summary = '; '.join(forecast_summaries)

                ctx = {
                    "city": city,
                    "dates": [data["date"] for data in all_forecast_data],
                    "forecast_summary": full_forecast_summary,
                    "forecast_details": all_forecast_data,
                    "unit_system": unit_system,
                    "weather_type": "forecast"
                }
                # Always attach the spoken summary so the command-center voice
                # fast-path speaks it directly (skipping the formatting LLM,
                # which otherwise risks generic filler like "Task completed.").
                # The forecast summary is a complete spoken answer — unlike the
                # current-weather branch above, there are no sub-day follow-ups
                # ("rain in the next hour?") that need the structured data.
                ctx["message"] = f"Forecast for {city}: {full_forecast_summary}"
                return CommandResponse.success_response(context_data=ctx)

            if len(target_dates) == 1:
                message = f"I couldn't find weather data for {target_dates[0].strftime('%B %d, %Y')}. The forecast only covers the next 8 days."
            else:
                date_strings = [d.strftime('%B %d') for d in target_dates]
                message = f"I couldn't find weather data for {', '.join(date_strings)}. The forecast only covers the next 8 days."

            logger.warning("Dates not found in forecast", detail=message)
            speak(message)
            return CommandResponse.error_response(
                error_details="Dates not found in forecast",
                context_data={
                    "city": city,
                    "dates": [d.strftime("%Y-%m-%d") for d in target_dates],
                    "forecast": None,
                    "unit_system": unit_system,
                    "weather_type": "forecast"
                }
            )

        message = "I couldn't retrieve the weather forecast."
        logger.warning("Could not retrieve weather forecast")
        speak(message)
        return CommandResponse.error_response(
            error_details="Could not retrieve weather forecast",
            context_data={
                "forecast": None,
                "unit_system": unit_system,
                "weather_type": "forecast"
            }
        )


def get_current_location():
    try:
        response = httpx.get("http://ip-api.com/json/", timeout=5)
        if response.status_code == 200:
            data = response.json()
            city = data.get("city")
            region = data.get("region")
            country = data.get("countryCode")
            if city and region and country:
                return f"{city},{region},{country}"
            elif city and country:
                return f"{city},{country}"
            return city
        return None
    except httpx.HTTPError as e:
        logger.error("Error getting location", error=str(e))
        return None
