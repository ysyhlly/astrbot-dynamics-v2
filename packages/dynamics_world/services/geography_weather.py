"""Real-world geography, dual-backend POI engine (Amap + OSM fallback), and simulated/Open-Meteo weather service."""

from __future__ import annotations

import hashlib
import json
import math
import time
from typing import Any

from ..defaults import CLIMATES, DEFAULT_TIMEZONE, GEO_PROVIDERS
from ..store import WorldSQLiteStore
from .geo_math import (
    classify_amap_kind as _classify_amap_kind,
)
from .geo_math import (
    classify_osm_kind as _classify_osm_kind,
)
from .geo_math import (
    clean_geo_text as _clean_text,
)
from .geo_math import (
    distance_km,
    gcj02_to_wgs84,
    simulate_weather,
    validate_coordinate,
    validate_timezone,
    weather_condition,
    wgs84_to_gcj02,
)
from .geo_math import (
    parse_osm_addr as _parse_osm_addr,
)

_USER_AGENT = "AstrBot-DynamicsWorld/2.0 (real-geo-cache)"
_AMAP_POI_TYPES = "050500|060400|110101|050100|060200|140500"

__all__ = [
    "GeographyWeatherService",
    "distance_km",
    "gcj02_to_wgs84",
    "simulate_weather",
    "validate_coordinate",
    "validate_timezone",
    "weather_condition",
    "wgs84_to_gcj02",
]


class GeographyWeatherService:
    """Manages real-world anchor, cached nearby POIs (Amap/OSM), traffic hints, and cached weather."""

    def __init__(self, store: WorldSQLiteStore, *, default_tz: str = DEFAULT_TIMEZONE, **_compat: Any) -> None:
        self.store = store
        self.default_tz = default_tz
        self.default_mode, self.default_climate, self.cache_ttl_seconds = "simulated", "temperate", 1800.0
        self.geo_provider, self.amap_api_key = "auto", ""
        self.geo_poi_radius_m, self.geo_poi_cache_ttl_hours, self.geo_traffic_enabled = 2500, 24, True

    def apply_config(self, cfg: dict[str, Any]) -> None:
        self.default_tz = str(cfg.get("timezone") or DEFAULT_TIMEZONE)
        mode = str(cfg.get("weather_mode") or "simulated").strip()
        self.default_mode = mode if mode in {"simulated", "open_meteo"} else "simulated"
        clim = str(cfg.get("weather_climate") or "temperate").strip()
        self.default_climate = clim if clim in CLIMATES else "temperate"
        self.cache_ttl_seconds = max(60.0, float(cfg.get("weather_cache_ttl_seconds") or 1800.0))
        prov = str(cfg.get("geo_provider") or "auto").strip().lower()
        self.geo_provider = prov if prov in GEO_PROVIDERS else "auto"
        self.amap_api_key = str(cfg.get("amap_api_key") or "").strip()
        self.geo_poi_radius_m = max(500, min(10000, int(cfg.get("geo_poi_radius_m") or 2500)))
        self.geo_poi_cache_ttl_hours = max(1, min(168, int(cfg.get("geo_poi_cache_ttl_hours") or 24)))
        raw_traffic = cfg.get("geo_traffic_enabled")
        self.geo_traffic_enabled = True if raw_traffic is None else bool(raw_traffic)

    def _effective_provider(self) -> str:
        if self.geo_provider in {"manual", "osm", "amap"}:
            return self.geo_provider
        return "amap" if self.amap_api_key else "osm"

    def _redact_geo_error(self, text: str) -> str:
        msg = str(text or "")
        if self.amap_api_key:
            msg = msg.replace(self.amap_api_key, "[REDACTED]")
        import re
        msg = re.sub(r"([?&]key=)[^&\s]+", r"\1[REDACTED]", msg, flags=re.IGNORECASE)
        return msg[:180]

    def _default_real_map(self, persona_id: str) -> dict[str, Any]:
        lon, lat = 121.445, 31.223
        return {
            "map_type": "real", "revision": 1, "name": "上海·静安区", "city": "上海", "district": "静安区",
            "home_label": "家里", "center": [lon, lat], "timezone": self.default_tz, "walking_kmh": 4.5,
            "places": [{"id": "home", "name": "家里", "x": lon, "y": lat, "kind": "home", "source": "manual"}],
            "poi_cache_meta": {"provider": self._effective_provider(), "updated_at": 0.0, "status": "uninitialized"},
            "traffic_hint": {"summary": "", "updated_at": 0.0}, "actor_place_id": "home",
        }

    def _normalize_map_doc(self, persona_id: str, doc: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        if not isinstance(doc, dict):
            return self._default_real_map(persona_id), True
        center = doc.get("center")
        valid_center = (
            isinstance(center, list) and len(center) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in center)
            and -180.0 <= float(center[0]) <= 180.0 and -85.0 <= float(center[1]) <= 85.0
        )
        if doc.get("map_type") != "real" or not valid_center:
            migrated = self._default_real_map(persona_id)
            migrated["revision"] = int(doc.get("revision") or 1) + 1
            migrated["timezone"] = str(doc.get("timezone") or self.default_tz)
            return migrated, True
        lon, lat = float(center[0]), float(center[1])
        city, district = _clean_text(doc.get("city") or doc.get("name") or "上海", 40), _clean_text(doc.get("district") or "", 40)
        home_label = _clean_text(doc.get("home_label") or "家里", 40) or "家里"
        places, has_home, changed = [], False, False
        for p in (doc.get("places") if isinstance(doc.get("places"), list) else []):
            if not isinstance(p, dict):
                continue
            pid, pname = str(p.get("id") or "").strip(), _clean_text(p.get("name"), 60)
            try:
                px, py = float(p.get("x", lon)), float(p.get("y", lat))
            except (TypeError, ValueError):
                continue
            if not pid or not pname or not (-180.0 <= px <= 180.0 and -85.0 <= py <= 85.0):
                continue
            entry: dict[str, Any] = {
                "id": pid, "name": pname, "x": px, "y": py,
                "kind": _clean_text(p.get("kind") or ("home" if pid == "home" else "landmark"), 24) or "landmark",
                "source": _clean_text(p.get("source") or "manual", 20) or "manual",
            }
            if p.get("address"):
                entry["address"] = _clean_text(p.get("address"), 120)
            if p.get("distance_m") is not None:
                try:
                    entry["distance_m"] = max(0, int(p["distance_m"]))
                except (TypeError, ValueError):
                    pass
            has_home = has_home or pid == "home"
            places.append(entry)
        if not has_home:
            places.insert(0, {"id": "home", "name": home_label, "x": lon, "y": lat, "kind": "home", "source": "manual"})
            changed = True
        meta = doc.get("poi_cache_meta") if isinstance(doc.get("poi_cache_meta"), dict) else {"provider": self._effective_provider(), "updated_at": 0.0, "status": "uninitialized"}
        traffic = doc.get("traffic_hint") if isinstance(doc.get("traffic_hint"), dict) else {"summary": "", "updated_at": 0.0}
        return {
            "map_type": "real", "revision": int(doc.get("revision") or 1),
            "name": _clean_text(doc.get("name") or (f"{city}·{district}" if district else city), 60),
            "city": city, "district": district, "home_label": home_label, "center": [lon, lat],
            "timezone": str(doc.get("timezone") or self.default_tz),
            "walking_kmh": max(1.0, min(15.0, float(doc.get("walking_kmh") or 4.5))),
            "places": places[:64], "poi_cache_meta": meta, "traffic_hint": traffic,
            "actor_place_id": str(doc.get("actor_place_id") or "home"),
        }, changed

    def get_map(self, persona_id: str) -> dict[str, Any]:
        """Non-blocking cached real-world map lookup (ZERO network I/O)."""
        raw = self.store.get_map(persona_id)
        doc, changed = self._normalize_map_doc(persona_id, raw)
        if raw is None or changed:
            self.store.save_map(persona_id, "real", doc["revision"], doc)
        return {**doc, "effective_provider": self._effective_provider()}

    def get_geo_cached(self, persona_id: str) -> dict[str, Any]:
        """Zero-I/O geographic summary for decision/reply context hot paths."""
        doc = self.get_map(persona_id)
        return {**doc, "nearby_pois": [p for p in doc.get("places") or [] if p.get("id") != "home" and p.get("kind") != "home"]}

    def list_nearby_pois(self, persona_id: str, *, limit: int = 8) -> list[dict[str, Any]]:
        doc = self.get_map(persona_id)
        return [p for p in (doc.get("places") or []) if p.get("id") != "home" and p.get("kind") != "home"][: max(1, int(limit))]

    def needs_poi_refresh(self, persona_id: str, *, now: float | None = None) -> bool:
        if self.geo_provider == "manual":
            return False
        ts = time.time() if now is None else float(now)
        meta = self.get_map(persona_id).get("poi_cache_meta") or {}
        if str(meta.get("status") or "") == "error" and float(meta.get("attempted_at") or 0.0) > 0 and (ts - float(meta["attempted_at"])) < 600.0:
            return False
        updated = float(meta.get("updated_at") or 0.0)
        return updated <= 0.0 or (ts - updated) >= float(self.geo_poi_cache_ttl_hours) * 3600.0

    def configure_real_map(
        self, persona_id: str, *, name: str = "", city: str = "", district: str = "", home_label: str = "",
        latitude: float | None = None, longitude: float | None = None, tz_name: str = "", walking_kmh: float = 4.5,
    ) -> dict[str, Any]:
        cur = self.get_map(persona_id)
        cur_lon, cur_lat = float(cur["center"][0]), float(cur["center"][1])
        lat = validate_coordinate(latitude, 85.0, "纬度") if latitude is not None else cur_lat
        lon = validate_coordinate(longitude, 180.0, "经度") if longitude is not None else cur_lon
        cur_tz = str(cur.get("timezone") or self.default_tz)
        zone = validate_timezone(tz_name or cur_tz)
        clean_city = _clean_text(city or name or cur.get("city") or "上海", 40) or "上海"
        clean_district = _clean_text(district if district else ("" if city and city != cur.get("city") else cur.get("district", "")), 40)
        clean_home = _clean_text(home_label or cur.get("home_label") or "家里", 40) or "家里"
        display_name = _clean_text(name or (f"{clean_city}·{clean_district}" if clean_district else clean_city), 60)
        moved_far = distance_km((cur_lon, cur_lat), (lon, lat)) > 2.0
        tz_changed = zone != cur_tz
        manual_places = [p for p in (cur.get("places") or []) if p.get("id") != "home" and p.get("source") == "manual" and not moved_far]
        auto_places = [] if moved_far else [p for p in (cur.get("places") or []) if p.get("id") != "home" and p.get("source") != "manual"]
        places = [{"id": "home", "name": clean_home, "x": lon, "y": lat, "kind": "home", "source": "manual"}, *manual_places, *auto_places]
        meta = {"provider": self._effective_provider(), "updated_at": 0.0, "status": "pending"} if (moved_far or not auto_places) else dict(cur.get("poi_cache_meta") or {})
        rev = int(cur.get("revision", 0)) + 1
        doc = {
            "map_type": "real", "revision": rev, "name": display_name,
            "city": clean_city, "district": clean_district, "home_label": clean_home, "center": [lon, lat], "timezone": zone,
            "walking_kmh": max(1.0, min(15.0, float(walking_kmh))), "places": places[:64], "poi_cache_meta": meta,
            "traffic_hint": {"summary": "", "updated_at": 0.0} if moved_far else dict(cur.get("traffic_hint") or {"summary": "", "updated_at": 0.0}),
            "actor_place_id": "home",
        }
        self.store.save_map(persona_id, "real", rev, doc)
        w_settings, w_snap = self.store.get_weather_record(persona_id)
        eff_mode = str(w_settings.get("mode") or self.default_mode)
        eff_climate = str(w_settings.get("climate") or self.default_climate)
        if eff_mode == "open_meteo":
            new_ws = {**w_settings, "mode": "open_meteo", "timezone": zone, "latitude": lat, "longitude": lon}
            stale_snap = dict(w_snap) if isinstance(w_snap, dict) else simulate_weather(persona_id, time.time(), climate=eff_climate, tz_name=zone)
            if moved_far or tz_changed or not isinstance(w_snap, dict):
                stale_snap = simulate_weather(persona_id, time.time(), climate=eff_climate, tz_name=zone)
                stale_snap["updated_at"] = 0.0
                stale_snap["timezone"] = zone
            self.store.save_weather_record(persona_id, new_ws, stale_snap)
        elif moved_far or tz_changed:
            new_ws = {**w_settings, "timezone": zone}
            fresh_sim = simulate_weather(persona_id, time.time(), climate=eff_climate, tz_name=zone)
            self.store.save_weather_record(persona_id, new_ws, fresh_sim)
        return {**doc, "effective_provider": self._effective_provider()}

    async def configure_real_location_async(
        self, persona_id: str, *, name: str = "", city: str = "", district: str = "", home_label: str = "",
        latitude: float | None = None, longitude: float | None = None, tz_name: str = "",
        walking_kmh: float = 4.5, geocode: bool = True, refresh_pois: bool = True,
    ) -> dict[str, Any]:
        cur = self.get_map(persona_id)
        cur_lon, cur_lat = float(cur["center"][0]), float(cur["center"][1])
        lat, lon = latitude, longitude
        clean_name, r_city, r_district = str(name or "").strip(), str(city or "").strip(), str(district or "").strip()
        clean_home = str(home_label or "").strip()
        entered = clean_name or r_city or r_district
        same_coords = lat is not None and lon is not None and abs(float(lon) - cur_lon) < 1e-4 and abs(float(lat) - cur_lat) < 1e-4
        place_changed = bool(entered) and (
            (bool(clean_name) and clean_name not in {str(cur.get("name") or "").strip(), str(cur.get("home_label") or "").strip()})
            or (bool(r_city) and r_city != str(cur.get("city") or "").strip())
            or (bool(r_district) and r_district != str(cur.get("district") or "").strip())
        )
        if geocode and self.geo_provider != "manual":
            if entered and (lat is None or lon is None or (same_coords and place_changed)):
                parts = [p for p in dict.fromkeys((r_city, r_district, clean_name)) if p]
                q_parts = [p for p in parts if not any(p != o and p in o for o in parts)]
                if geo := await self._geocode_forward(" ".join(q_parts or parts)):
                    lon, lat = geo["lon"], geo["lat"]
                    r_district = geo.get("district") or r_district
                    r_city = geo.get("city") or r_city
                    if not clean_name and entered != r_city:
                        clean_name = entered
            elif lat is not None and lon is not None and (not r_city or not r_district):
                if rev := await self._geocode_reverse(float(lon), float(lat)):
                    r_city, r_district = r_city or rev.get("city", ""), r_district or rev.get("district", "")
        with self.store.atomic_write():
            if self.get_map(persona_id)["revision"] != cur["revision"]:
                raise ValueError("位置已更新，请刷新后重试")
            doc = self.configure_real_map(persona_id, name=clean_name, city=r_city, district=r_district,
                                          home_label=clean_home, latitude=lat, longitude=lon,
                                          tz_name=tz_name, walking_kmh=walking_kmh)
        return (await self.refresh_nearby_pois(persona_id, force=True)) if (refresh_pois and self.geo_provider != "manual") else doc

    async def refresh_nearby_pois(
        self, persona_id: str, *, force: bool = False, include_traffic: bool = False, now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        doc = self.get_map(persona_id)
        doc.pop("effective_provider", None)
        if self.geo_provider == "manual":
            doc["poi_cache_meta"] = {"provider": "manual", "updated_at": ts, "status": "manual_only"}
            doc["revision"] = int(doc.get("revision") or 1) + 1
            self.store.save_map(persona_id, "real", doc["revision"], doc)
            return {**doc, "effective_provider": "manual"}
        if not force and not include_traffic and not self.needs_poi_refresh(persona_id, now=ts):
            return {**doc, "effective_provider": self._effective_provider()}
        lon, lat = float(doc["center"][0]), float(doc["center"][1])
        request = (doc["revision"], doc["center"], self.geo_provider, self.geo_poi_radius_m)
        pois, used_provider, last_err = [], "", ""
        traffic_hint = dict(doc.get("traffic_hint") or {"summary": "", "updated_at": 0.0})
        if self.amap_api_key and self.geo_provider in {"auto", "amap"}:
            try:
                pois, used_provider = await self._fetch_amap_pois(lon, lat), "amap"
                if include_traffic and self.geo_traffic_enabled and (hint := await self._fetch_amap_traffic(lon, lat)):
                    traffic_hint = {"summary": hint, "updated_at": ts}
            except Exception as exc:
                last_err = self._redact_geo_error(f"amap: {exc}")
        elif self.geo_provider == "amap" and not self.amap_api_key:
            last_err = "amap_api_key_missing"
        if not used_provider and self.geo_provider in {"auto", "osm"}:
            try:
                pois, used_provider = await self._fetch_osm_pois(lon, lat), "osm"
            except Exception as exc:
                last_err = self._redact_geo_error(f"{last_err}; osm: {exc}".strip("; "))
        if used_provider:
            manual = [p for p in (doc.get("places") or []) if p.get("id") == "home" or p.get("source") == "manual"]
            seen = {str(p.get("name") or "").strip().lower() for p in manual}
            merged = []
            for poi in pois:
                nm = str(poi.get("name") or "").strip()
                if nm and nm.lower() not in seen:
                    seen.add(nm.lower())
                    merged.append(poi)
                    if len(merged) >= 12:
                        break
            doc["places"] = [*manual, *merged][:64]
            doc["poi_cache_meta"] = {"provider": used_provider, "updated_at": ts, "attempted_at": ts, "status": "ok", "count": len(merged)}
            doc["traffic_hint"] = traffic_hint
        else:
            prev_updated = float((doc.get("poi_cache_meta") or {}).get("updated_at") or 0.0)
            doc["poi_cache_meta"] = {"provider": self._effective_provider(), "updated_at": prev_updated, "attempted_at": ts, "status": "error", "error": self._redact_geo_error(last_err) or "poi_fetch_unavailable"}
        with self.store.atomic_write():
            current = self.get_map(persona_id)
            if request != (current["revision"], current["center"], self.geo_provider, self.geo_poi_radius_m):
                return current
            for key in ("places", "traffic_hint", "poi_cache_meta"):
                current[key] = doc[key]
            current.pop("effective_provider", None)
            current["revision"] += 1
            self.store.save_map(persona_id, "real", current["revision"], current)
            return {**current, "effective_provider": self._effective_provider()}

    async def _http_json(self, method: str, url: str, *, params: dict[str, Any] | None = None, data: dict[str, Any] | None = None) -> Any:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.request(method, url, params=params, data=data, headers={"User-Agent": _USER_AGENT}, allow_redirects=False) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                return json.loads(await resp.text())

    async def _geocode_forward(self, query: str, *, city_hint: str = "") -> dict[str, Any] | None:
        if self.amap_api_key and self.geo_provider in {"auto", "amap"}:
            try:
                pdata = await self._http_json("GET", "https://restapi.amap.com/v3/place/text", params={"key": self.amap_api_key, "keywords": query, "offset": 1, "page": 1, "extensions": "base"})
                pois = pdata.get("pois") if isinstance(pdata, dict) else None
                if str((pdata or {}).get("status")) == "1" and isinstance(pois, list) and pois and len(parts := str(pois[0].get("location") or "").split(",")) == 2:
                    wlon, wlat = gcj02_to_wgs84(float(parts[0]), float(parts[1]))
                    return {"lon": wlon, "lat": wlat, "city": _clean_text(pois[0].get("cityname") or pois[0].get("pname"), 40), "district": _clean_text(pois[0].get("adname"), 40)}
            except Exception:
                pass
            try:
                data = await self._http_json("GET", "https://restapi.amap.com/v3/geocode/geo", params={"key": self.amap_api_key, "address": query})
                geos = data.get("geocodes") if isinstance(data, dict) else None
                if str((data or {}).get("status")) == "1" and isinstance(geos, list) and geos and len(parts := str(geos[0].get("location") or "").split(",")) == 2:
                    wlon, wlat = gcj02_to_wgs84(float(parts[0]), float(parts[1]))
                    return {"lon": wlon, "lat": wlat, "city": _clean_text(geos[0].get("city") or geos[0].get("province"), 40), "district": _clean_text(geos[0].get("district"), 40)}
            except Exception:
                pass
        if self.geo_provider in {"auto", "osm"}:
            try:
                data = await self._http_json("GET", "https://nominatim.openstreetmap.org/search", params={"q": query, "format": "json", "limit": 1, "addressdetails": 1})
                if isinstance(data, list) and data:
                    return {"lon": float(data[0]["lon"]), "lat": float(data[0]["lat"]), **_parse_osm_addr(data[0].get("address"))}
            except Exception:
                pass
        return None

    async def _geocode_reverse(self, lon: float, lat: float) -> dict[str, Any] | None:
        if self.amap_api_key and self.geo_provider in {"auto", "amap"}:
            try:
                glon, glat = wgs84_to_gcj02(lon, lat)
                data = await self._http_json("GET", "https://restapi.amap.com/v3/geocode/regeo", params={"key": self.amap_api_key, "location": f"{glon:.6f},{glat:.6f}", "extensions": "base"})
                comp = ((data.get("regeocode") or {}).get("addressComponent") or {}) if isinstance(data, dict) else {}
                if str(data.get("status")) == "1" and isinstance(comp, dict):
                    return {"city": _clean_text(comp.get("city") or comp.get("province"), 40), "district": _clean_text(comp.get("district"), 40)}
            except Exception:
                pass
        if self.geo_provider in {"auto", "osm"}:
            try:
                data = await self._http_json("GET", "https://nominatim.openstreetmap.org/reverse", params={"lon": f"{lon:.6f}", "lat": f"{lat:.6f}", "format": "json", "addressdetails": 1})
                if isinstance(data, dict) and data.get("address"):
                    return _parse_osm_addr(data.get("address"))
            except Exception:
                pass
        return None

    async def _fetch_amap_pois(self, lon: float, lat: float) -> list[dict[str, Any]]:
        glon, glat = wgs84_to_gcj02(lon, lat)
        data = await self._http_json("GET", "https://restapi.amap.com/v3/place/around", params={"key": self.amap_api_key, "location": f"{glon:.6f},{glat:.6f}", "radius": self.geo_poi_radius_m, "types": _AMAP_POI_TYPES, "offset": 20, "page": 1, "extensions": "base"})
        if not isinstance(data, dict) or str(data.get("status")) != "1":
            raise RuntimeError(str((data or {}).get("info") or "amap_status_error"))
        out: list[dict[str, Any]] = []
        for item in data.get("pois") or []:
            if not isinstance(item, dict):
                continue
            name, loc_parts = _clean_text(item.get("name"), 60), str(item.get("location") or "").split(",")
            if not name or len(loc_parts) != 2:
                continue
            try:
                plon, plat = gcj02_to_wgs84(float(loc_parts[0]), float(loc_parts[1]))
            except ValueError:
                continue
            dist = item.get("distance")
            out.append({"id": f"poi_{hashlib.sha256((str(item.get('id') or '') + name).encode()).hexdigest()[:8]}", "name": name, "address": _clean_text(item.get("address"), 100), "x": plon, "y": plat, "kind": _classify_amap_kind(str(item.get("type") or ""), str(item.get("typecode") or "")), "distance_m": int(float(dist)) if dist not in (None, "", []) else int(distance_km((lon, lat), (plon, plat)) * 1000), "source": "amap"})
        return sorted(out, key=lambda p: int(p.get("distance_m") or 99999))

    async def _fetch_amap_traffic(self, lon: float, lat: float) -> str:
        glon, glat = wgs84_to_gcj02(lon, lat)
        data = await self._http_json("GET", "https://restapi.amap.com/v3/traffic/status/circle", params={"key": self.amap_api_key, "location": f"{glon:.6f},{glat:.6f}", "radius": min(3000, self.geo_poi_radius_m)})
        info = data.get("trafficinfo") if isinstance(data, dict) and str(data.get("status")) == "1" and isinstance(data.get("trafficinfo"), dict) else {}
        return _clean_text(info.get("description"), 120)

    async def _fetch_osm_pois(self, lon: float, lat: float) -> list[dict[str, Any]]:
        r = self.geo_poi_radius_m
        query = f'[out:json][timeout:8];(node["amenity"~"cafe|restaurant|library"](around:{r},{lat:.6f},{lon:.6f});node["shop"~"books|convenience"](around:{r},{lat:.6f},{lon:.6f});node["leisure"="park"](around:{r},{lat:.6f},{lon:.6f}););out body 24;'
        data = await self._http_json("POST", "https://overpass-api.de/api/interpreter", data={"data": query})
        elements = data.get("elements") if isinstance(data, dict) else None
        if not isinstance(elements, list):
            raise RuntimeError("invalid_overpass_response")
        out: list[dict[str, Any]] = []
        for el in elements:
            if not isinstance(el, dict) or el.get("lon") is None or el.get("lat") is None:
                continue
            tags = el.get("tags") if isinstance(el.get("tags"), dict) else {}
            if not (name := _clean_text(tags.get("name:zh") or tags.get("name"), 60)):
                continue
            plon, plat = float(el["lon"]), float(el["lat"])
            out.append({"id": f"poi_{hashlib.sha256((str(el.get('id') or '') + name).encode()).hexdigest()[:8]}", "name": name, "address": _clean_text(tags.get("addr:street") or tags.get("addr:full") or "", 100), "x": plon, "y": plat, "kind": _classify_osm_kind(tags), "distance_m": int(distance_km((lon, lat), (plon, plat)) * 1000), "source": "osm"})
        return sorted(out, key=lambda p: int(p.get("distance_m") or 99999))

    def reset_map(self, persona_id: str) -> dict[str, Any]:
        doc = self._default_real_map(persona_id)
        doc["revision"] = int((self.store.get_map(persona_id) or {}).get("revision", 0)) + 1
        self.store.save_map(persona_id, "real", doc["revision"], doc)
        return {**doc, "effective_provider": self._effective_provider()}

    def upsert_place(self, persona_id: str, *, place_id: str, name: str, x: float, y: float, kind: str = "landmark", address: str = "") -> dict[str, Any]:
        clean_name = _clean_text(name, 60)
        if not clean_name:
            raise ValueError("地点名称不能为空")
        px, py = validate_coordinate(x, 180.0, "经度"), validate_coordinate(y, 85.0, "纬度")
        doc = self.get_map(persona_id)
        doc.pop("effective_provider", None)
        pid = str(place_id or "").strip() or hashlib.sha256(clean_name.encode()).hexdigest()[:8]
        places = [p for p in (doc.get("places") or []) if p.get("id") != pid]
        dist_m = int(distance_km((float(doc["center"][0]), float(doc["center"][1])), (px, py)) * 1000)
        entry: dict[str, Any] = {"id": pid, "name": clean_name, "x": px, "y": py, "kind": _clean_text(kind or "landmark", 24) or "landmark", "distance_m": dist_m, "source": "manual"}
        if address:
            entry["address"] = _clean_text(address, 100)
        places.append(entry)
        doc["places"], doc["revision"] = places[:64], int(doc.get("revision", 0)) + 1
        self.store.save_map(persona_id, "real", doc["revision"], doc)
        return {**doc, "effective_provider": self._effective_provider()}

    def delete_place(self, persona_id: str, *, place_id: str) -> dict[str, Any]:
        if place_id == "home":
            raise ValueError("默认住处锚点不可删除")
        doc = self.get_map(persona_id)
        doc.pop("effective_provider", None)
        doc["places"] = [p for p in (doc.get("places") or []) if p.get("id") != place_id]
        if doc.get("actor_place_id") == place_id:
            doc["actor_place_id"] = "home"
        doc["revision"] = int(doc.get("revision", 0)) + 1
        self.store.save_map(persona_id, "real", doc["revision"], doc)
        return {**doc, "effective_provider": self._effective_provider()}

    def plan_route(self, persona_id: str, *, destination_id: str) -> dict[str, Any]:
        doc = self.get_map(persona_id)
        doc.pop("effective_provider", None)
        places = {p["id"]: p for p in doc.get("places") or []}
        start = places.get(doc.get("actor_place_id") or "home") or places.get("home")
        end = places.get(destination_id)
        if not start or not end:
            raise KeyError("起点或目的地不存在")
        dist = distance_km((float(start["x"]), float(start["y"])), (float(end["x"]), float(end["y"])))
        duration = max(60.0, dist / float(doc.get("walking_kmh", 4.5)) * 3600.0)
        doc["actor_place_id"], doc["revision"] = destination_id, int(doc.get("revision", 1)) + 1
        self.store.save_map(persona_id, "real", doc["revision"], doc)
        return {"from": start["name"], "to": end["name"], "destination_id": destination_id, "distance_km": round(dist, 2), "duration_seconds": round(duration, 1), "map_type": "real"}

    def _is_weather_cache_valid(self, cached: dict[str, Any], *, mode: str, climate: str, tz_name: str, now: float) -> bool:
        if mode == "open_meteo" and cached.get("timezone") == tz_name and cached.get("fallback_reason"):
            return float(cached.get("retry_after") or 0) > now
        updated_at = float(cached.get("updated_at") or 0.0)
        if updated_at <= 0.0 or (now - updated_at) >= self.cache_ttl_seconds:
            return False
        cached_mode = str(cached.get("mode") or "")
        if cached_mode != mode:
            return False
        cached_tz = str(cached.get("timezone") or "")
        if cached_tz and cached_tz != tz_name:
            return False
        if mode == "simulated":
            cached_climate = str(cached.get("climate") or "")
            if cached_climate and cached_climate != climate:
                return False
        return True

    def get_weather_cached(self, persona_id: str, *, now: float | None = None) -> tuple[dict[str, Any], bool]:
        """Non-blocking cache/simulated weather lookup (ZERO network I/O); returns `(snapshot, needs_refresh)`."""
        ts = time.time() if now is None else float(now)
        settings, cached = self.store.get_weather_record(persona_id)
        mode, climate, tz_name = str(settings.get("mode") or self.default_mode), str(settings.get("climate") or self.default_climate), str(settings.get("timezone") or self.default_tz)
        if cached:
            if self._is_weather_cache_valid(cached, mode=mode, climate=climate, tz_name=tz_name, now=ts):
                return cached, False
            if mode == "open_meteo":
                return cached, True
        snap = simulate_weather(persona_id, ts, climate=climate, tz_name=tz_name)
        if mode == "open_meteo":
            # Keep updated_at=0 so subsequent checks still know live open_meteo refresh is pending.
            snap["updated_at"] = 0.0
        self.store.save_weather_record(persona_id, settings, snap)
        return snap, (mode == "open_meteo")

    def _resolve_weather_coords(self, persona_id: str, settings: dict[str, Any]) -> tuple[float | None, float | None]:
        if settings.get("latitude") is not None and settings.get("longitude") is not None:
            return float(settings["latitude"]), float(settings["longitude"])
        center = self.get_map(persona_id).get("center")
        return (float(center[1]), float(center[0])) if isinstance(center, list) and len(center) == 2 else (None, None)

    async def get_weather(self, persona_id: str, *, force_refresh: bool = False, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        settings, cached = self.store.get_weather_record(persona_id)
        mode, climate, tz_name = str(settings.get("mode") or self.default_mode), str(settings.get("climate") or self.default_climate), str(settings.get("timezone") or self.default_tz)
        if cached and not force_refresh and self._is_weather_cache_valid(cached, mode=mode, climate=climate, tz_name=tz_name, now=ts):
            return cached
        defaults = (self.default_mode, self.default_climate, self.default_tz)
        fallback_reason = ""
        snap = None
        if mode == "open_meteo":
            lat, lon = self._resolve_weather_coords(persona_id, settings)
            if lat is not None and lon is not None:
                try:
                    snap = await self._fetch_open_meteo(lat, lon, tz_name, ts)
                except Exception as exc:
                    fallback_reason = f"open_meteo_error: {exc}"
            else:
                fallback_reason = "missing_coordinates"
        if snap is None:
            snap = simulate_weather(persona_id, ts, climate=climate, tz_name=tz_name)
        if fallback_reason:
            if cached and cached.get("mode") == "open_meteo" and cached.get("updated_at"):
                snap = dict(cached)
            snap.update(fallback_reason=fallback_reason, retry_after=ts + 600, timezone=tz_name)
        with self.store.atomic_write():
            fresh_settings, fresh_snapshot = self.store.get_weather_record(persona_id)
            if ((fresh_settings, fresh_snapshot) != (settings, cached)
                    or defaults != (self.default_mode, self.default_climate, self.default_tz)
                    or (mode == "open_meteo" and (lat, lon) != self._resolve_weather_coords(persona_id, fresh_settings))):
                return fresh_snapshot or self.get_weather_cached(persona_id, now=ts)[0]
            self.store.save_weather_record(persona_id, fresh_settings, snap)
            return snap

    def configure_weather(self, persona_id: str, *, mode: str = "simulated", climate: str = "temperate", tz_name: str = "", latitude: float | None = None, longitude: float | None = None) -> dict[str, Any]:
        if mode not in {"simulated", "open_meteo"}:
            raise ValueError("天气模式仅支持 simulated / open_meteo")
        if climate not in CLIMATES:
            raise ValueError(f"不支持的气候类型：{climate}")
        zone = validate_timezone(tz_name or self.default_tz)
        settings: dict[str, Any] = {"mode": mode, "climate": climate, "timezone": zone}
        if latitude is not None and longitude is not None:
            settings["latitude"], settings["longitude"] = validate_coordinate(latitude, 85.0, "纬度"), validate_coordinate(longitude, 180.0, "经度")
        snap = simulate_weather(persona_id, time.time(), climate=climate, tz_name=zone)
        if mode == "open_meteo":
            # Mark placeholder simulated snapshot as stale so next weather read fetches live Open-Meteo immediately.
            snap["updated_at"] = 0.0
        self.store.save_weather_record(persona_id, settings, snap)
        return {"settings": settings, "weather": snap}

    async def _fetch_open_meteo(self, lat: float, lon: float, tz_name: str, now: float) -> dict[str, Any]:
        cur = (await self._http_json("GET", "https://api.open-meteo.com/v1/forecast", params={"latitude": lat, "longitude": lon, "timezone": tz_name, "current": "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,is_day"})).get("current") or {}
        code = int(cur.get("weather_code", 0))
        label, effect = weather_condition(code)
        return {"mode": "open_meteo", "timezone": tz_name, "forecast": [], "updated_at": now, "current": {"time": now, "temperature": cur.get("temperature_2m"), "apparent_temperature": cur.get("apparent_temperature"), "precipitation": cur.get("precipitation", 0.0), "wind_speed": cur.get("wind_speed_10m", 0.0), "weather_code": code, "label": label, "effect": effect, "is_day": bool(cur.get("is_day", 1))}}
