"""Pure geography coordinate math, POI classifiers, and simulated weather helpers."""

from __future__ import annotations

import hashlib
import math
import random
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..defaults import CLIMATES, DEFAULT_TIMEZONE

_PI, _AXIS, _EE = math.pi, 6378245.0, 0.00669342162296594323
_AMAP_KIND_RULES = (
    ("0505", ("咖啡", "茶"), "cafe"),
    ("0604", ("书店",), "bookstore"),
    ("1101", ("公园", "广场"), "park"),
    ("1405", ("图书",), "library"),
    ("0602", ("便利店", "超市"), "convenience"),
    ("0501", ("餐", "食"), "restaurant"),
)


def validate_coordinate(value: Any, limit: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not -limit <= value <= limit:
        raise ValueError(f"{name} 超出有效范围")
    return float(value)


def validate_timezone(tz_name: str) -> str:
    if not isinstance(tz_name, str) or len(tz_name) > 80:
        raise ValueError("无效时区")
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"未知时区：{tz_name}") from None
    return tz_name


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lon1, lat1, lon2, lat2 = *map(math.radians, a), *map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0088 * 2 * math.asin(min(1.0, math.sqrt(h)))


def _out_of_china(lon: float, lat: float) -> bool:
    return not (73.66 <= lon <= 135.05 and 3.86 <= lat <= 53.55)


def _transform_lat(x: float, y: float) -> float:
    r = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    r += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    return r + (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0


def _transform_lon(x: float, y: float) -> float:
    r = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    r += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    return r + (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """Convert WGS84 `(lon, lat)` to GCJ02 `(lon, lat)` for Amap API calls."""
    if _out_of_china(lon, lat):
        return float(lon), float(lat)
    dlat, dlon = _transform_lat(lon - 105.0, lat - 35.0), _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = 1.0 - _EE * (math.sin(radlat) ** 2)
    sq = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_AXIS * (1.0 - _EE)) / (magic * sq) * _PI)
    dlon = (dlon * 180.0) / (_AXIS / sq * math.cos(radlat) * _PI)
    return round(lon + dlon, 6), round(lat + dlat, 6)


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    """Convert GCJ02 `(lon, lat)` returned by Amap back to WGS84 `(lon, lat)`."""
    if _out_of_china(lon, lat):
        return float(lon), float(lat)
    glon, glat = wgs84_to_gcj02(lon, lat)
    return round(lon * 2.0 - glon, 6), round(lat * 2.0 - glat, 6)


def weather_condition(code: int) -> tuple[str, str]:
    if code == 0:
        return "晴", "clear"
    if code in (1, 2, 3):
        return ("多云" if code < 3 else "阴"), "cloud"
    if code in (45, 48):
        return "雾", "fog"
    if code in (71, 73, 75, 77, 85, 86):
        return "雪", "snow"
    if code in (95, 96, 99):
        return "雷雨", "rain"
    return ("雨", "rain") if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82) else ("未知", "unknown")


def simulate_weather(
    persona_id: str, now: float, *, climate: str = "temperate", tz_name: str = DEFAULT_TIMEZONE, seed: str = ""
) -> dict[str, Any]:
    zone = ZoneInfo(validate_timezone(tz_name))
    base, amp, rain_prob = CLIMATES.get(climate, CLIMATES["temperate"])

    def _at(stamp: float) -> dict[str, Any]:
        dt = datetime.fromtimestamp(stamp, zone)
        rng = random.Random(hashlib.sha256(f"{persona_id}:{seed}:{climate}:{int(stamp // 10800)}".encode()).digest())
        temp = (
            base
            + amp * math.cos((dt.timetuple().tm_yday - 200) * 2 * math.pi / 365)
            + 3 * math.cos((dt.hour - 14) * math.pi / 12)
            + rng.uniform(-2, 2)
        )
        wet = rng.random() < rain_prob
        code = (73 if temp < 1 else 61) if wet else rng.choice([0, 0, 1, 2, 3])
        label, effect = weather_condition(code)
        return {
            "time": stamp, "temperature": round(temp, 1), "apparent_temperature": round(temp - 1.0, 1),
            "precipitation": round(rng.uniform(0.2, 3.0), 1) if wet else 0.0,
            "wind_speed": round(rng.uniform(2.0, 18.0), 1),
            "weather_code": code, "label": label, "effect": effect, "is_day": 6 <= dt.hour < 18,
        }

    local = datetime.fromtimestamp(now, zone)
    return {
        "mode": "simulated", "climate": climate, "timezone": tz_name, "current": _at(now),
        "forecast": [_at(now + h * 3600) for h in (3, 6, 9, 12, 18, 24)],
        "sunrise": local.replace(hour=6, minute=0, second=0, microsecond=0).timestamp(),
        "sunset": local.replace(hour=18, minute=0, second=0, microsecond=0).timestamp(),
        "updated_at": now,
    }


def classify_amap_kind(type_str: str, typecode: str = "") -> str:
    tc, ts = str(typecode or ""), str(type_str or "")
    for prefix, keywords, kind in _AMAP_KIND_RULES:
        if tc.startswith(prefix) or any(k in ts for k in keywords):
            return kind
    return "landmark"


def classify_osm_kind(tags: dict[str, Any]) -> str:
    a, s, le = str(tags.get("amenity") or ""), str(tags.get("shop") or ""), str(tags.get("leisure") or "")
    if a in {"cafe", "library", "restaurant"}:
        return a
    if s in {"books", "convenience"}:
        return "bookstore" if s == "books" else "convenience"
    return "park" if le == "park" else "landmark"


def clean_geo_text(val: Any, limit: int = 60) -> str:
    if isinstance(val, list):
        val = val[0] if val else ""
    return str(val or "").strip()[:limit]


def parse_osm_addr(addr: Any) -> dict[str, str]:
    d = addr if isinstance(addr, dict) else {}
    return {
        "city": clean_geo_text(d.get("city") or d.get("town") or d.get("state"), 40),
        "district": clean_geo_text(d.get("suburb") or d.get("city_district") or d.get("county"), 40),
    }
