"""Stdlib-only weather query tool (Open-Meteo primary + wttr.in fallback, no API key required)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = "LAI-Weather-Skill/1.0 (+https://github.com/ihuanglei/lai)"
DEFAULT_TIMEOUT = 12
MAX_DAYS = 7

# WMO Weather interpretation codes (Open-Meteo standard)
WMO_CODE_ZH: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "毛毛雨",
    53: "中等毛毛雨",
    55: "浓毛毛雨",
    56: "轻冻毛毛雨",
    57: "浓冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "轻冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "雷阵雨伴大冰雹",
}

_WIND_DIRECTIONS = ("北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风")


def describe_wmo_code(code: Any) -> str:
    """Convert an Open-Meteo WMO weather code into a readable description."""
    try:
        return WMO_CODE_ZH.get(int(code), f"未知天气({code})")
    except (TypeError, ValueError):
        return "未知"


def wind_direction_label(degrees: Any) -> str:
    """Convert wind direction in degrees (0-360) to an 8-point compass label."""
    try:
        deg = float(degrees) % 360.0
    except (TypeError, ValueError):
        return ""
    idx = int((deg + 22.5) // 45) % 8
    return _WIND_DIRECTIONS[idx]


def _http_get_json(url: str, timeout: int = DEFAULT_TIMEOUT) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        raw_bytes = resp.read(512_000)
        try:
            raw = raw_bytes.decode(charset, errors="replace")
        except LookupError:
            raw = raw_bytes.decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Unexpected JSON response format")
    return data


def _geocode_open_meteo(city: str) -> dict[str, Any] | None:
    """Resolve a city name to coordinates via Open-Meteo geocoding API."""
    candidates = [city.strip()]
    # Strip trailing Chinese administrative suffixes (e.g. "北京市" -> "北京") as fallback
    stripped = city.strip().rstrip("市区县省")
    if stripped and stripped != candidates[0]:
        candidates.append(stripped)

    for query in candidates:
        params = urllib.parse.urlencode(
            {"name": query, "count": 3, "language": "zh", "format": "json"}
        )
        data = _http_get_json(f"https://geocoding-api.open-meteo.com/v1/search?{params}")
        results = data.get("results") or []
        if results and isinstance(results[0], dict):
            return results[0]
    return None


def _fetch_open_meteo(city: str, days: int) -> dict[str, Any]:
    loc = _geocode_open_meteo(city)
    if not loc:
        raise LookupError(f"未找到城市「{city}」，请尝试更明确的城市名（如地级市或英文名）。")

    lat = loc["latitude"]
    lon = loc["longitude"]
    params = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "current": (
                "temperature_2m,relative_humidity_2m,apparent_temperature,"
                "weather_code,wind_speed_10m,wind_direction_10m"
            ),
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,"
                "precipitation_probability_max,sunrise,sunset"
            ),
            "timezone": "auto",
            "forecast_days": days,
        }
    )
    data = _http_get_json(f"https://api.open-meteo.com/v1/forecast?{params}")

    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    codes = daily.get("weather_code") or []
    t_max = daily.get("temperature_2m_max") or []
    t_min = daily.get("temperature_2m_min") or []
    rain_prob = daily.get("precipitation_probability_max") or []

    forecast: list[dict[str, Any]] = []
    for i, day_str in enumerate(dates[:days]):
        forecast.append(
            {
                "date": day_str,
                "condition": describe_wmo_code(codes[i] if i < len(codes) else None),
                "temp_min_c": t_min[i] if i < len(t_min) else None,
                "temp_max_c": t_max[i] if i < len(t_max) else None,
                "precipitation_prob_pct": rain_prob[i] if i < len(rain_prob) else None,
            }
        )

    loc_parts = [
        str(loc.get(k, "")).strip()
        for k in ("name", "admin1", "country")
        if str(loc.get(k, "")).strip()
    ]
    # Deduplicate consecutive identical names (e.g. "北京, 北京, 中国" -> "北京, 中国")
    dedup_parts: list[str] = []
    for part in loc_parts:
        if not dedup_parts or dedup_parts[-1] != part:
            dedup_parts.append(part)

    return {
        "source": "open-meteo",
        "location": {
            "name": ", ".join(dedup_parts) or city,
            "latitude": lat,
            "longitude": lon,
            "timezone": data.get("timezone", ""),
        },
        "current": {
            "time": cur.get("time", ""),
            "condition": describe_wmo_code(cur.get("weather_code")),
            "temp_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "wind_direction": wind_direction_label(cur.get("wind_direction_10m")),
        },
        "daily": forecast,
    }


def _fetch_wttr(city: str, days: int) -> dict[str, Any]:
    encoded = urllib.parse.quote(city.strip(), safe="")
    data = _http_get_json(f"https://wttr.in/{encoded}?format=j1&lang=zh")

    cur_list = data.get("current_condition") or [{}]
    cur = cur_list[0] if isinstance(cur_list[0], dict) else {}
    area_list = data.get("nearest_area") or [{}]
    area = area_list[0] if isinstance(area_list[0], dict) else {}

    def _first_val(obj: dict[str, Any], key: str) -> str:
        items = obj.get(key) or []
        if items and isinstance(items[0], dict):
            return str(items[0].get("value", "")).strip()
        return ""

    desc = _first_val(cur, "lang_zh") or _first_val(cur, "weatherDesc") or "未知"
    loc_parts = [p for p in (_first_val(area, "areaName"), _first_val(area, "region"), _first_val(area, "country")) if p]

    forecast: list[dict[str, Any]] = []
    for day in (data.get("weather") or [])[:days]:
        if not isinstance(day, dict):
            continue
        hourly = day.get("hourly") or []
        mid = hourly[len(hourly) // 2] if hourly and isinstance(hourly[len(hourly) // 2], dict) else {}
        day_desc = _first_val(mid, "lang_zh") or _first_val(mid, "weatherDesc") or "未知"
        forecast.append(
            {
                "date": day.get("date", ""),
                "condition": day_desc,
                "temp_min_c": day.get("mintempC"),
                "temp_max_c": day.get("maxtempC"),
                "precipitation_prob_pct": mid.get("chanceofrain"),
            }
        )

    return {
        "source": "wttr.in",
        "location": {
            "name": ", ".join(loc_parts) or city,
        },
        "current": {
            "time": cur.get("localObsDateTime", ""),
            "condition": desc,
            "temp_c": cur.get("temp_C"),
            "feels_like_c": cur.get("FeelsLikeC"),
            "humidity_pct": cur.get("humidity"),
            "wind_kmh": cur.get("windspeedKmph"),
            "wind_direction": cur.get("winddir16Point", ""),
        },
        "daily": forecast,
    }


def get_weather(city: str, days: int = 3) -> dict[str, Any]:
    """Query current weather and multi-day forecast for a city (no API key required)."""
    clean_city = (city or "").strip()
    if not clean_city:
        raise ValueError("请提供要查询的城市名称（如：北京、上海、深圳）。")

    try:
        forecast_days = max(1, min(int(days), MAX_DAYS))
    except (TypeError, ValueError):
        forecast_days = 3

    try:
        return _fetch_open_meteo(clean_city, forecast_days)
    except LookupError:
        # City not found in Open-Meteo geocoding -> try wttr.in before giving up
        try:
            return _fetch_wttr(clean_city, forecast_days)
        except Exception as fallback_exc:
            raise LookupError(
                f"未找到城市「{clean_city}」，请确认城市拼写或提供地级市名称（备用源也失败: {fallback_exc}）。"
            ) from fallback_exc
    except Exception as primary_exc:
        try:
            return _fetch_wttr(clean_city, forecast_days)
        except Exception as fallback_exc:
            raise RuntimeError(
                f"天气查询失败（Open-Meteo: {primary_exc}; wttr.in: {fallback_exc}）"
            ) from fallback_exc


TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_weather",
        "label": "查询天气",
        "label_arg": "city",
        "description": "查询指定城市的实时天气（温度、体感、湿度、风力）与未来 1~7 天天气预报，支持中英文城市名。",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市名称，支持中英文（例如：北京、上海、深圳、Tokyo）",
                },
                "days": {
                    "type": "integer",
                    "description": "预报天数（1~7，默认 3）",
                },
            },
            "required": ["city"],
        },
        "handler": get_weather,
    },
]
