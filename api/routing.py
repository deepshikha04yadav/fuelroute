"""
Route planning engine — zero station-geocoding architecture.

Flow:
1. Geocode start/end addresses (Nominatim with retry+backoff, Census Bureau fallback).
2. Single OSRM call → full polyline + distance/time.
3. Decode polyline; sample every SAMPLE_INTERVAL_MILES.
4. Label each waypoint with a US state using bounding-box lookup (no HTTP).
5. Greedy fuel-stop selection:
   - Advance along the route tracking remaining tank.
   - In the sweet-spot window (60-100% of tank), collect candidate states.
   - Pick the cheapest station from any of those states.
   - The stop's map pin = the route waypoint where we decided to stop.
   - No geocoding of stations needed at all.
6. Cost = gallons × price at each stop.

Total external HTTP calls per request:
  - 2 Nominatim calls (start + end geocoding, cached after first use)
  - 1 OSRM call (always exactly 1)
  - 0 calls for station geocoding (eliminated entirely)
"""
import math
import time
import threading
import requests
from typing import Optional

from .fuel_data import haversine_miles, US_STATES

# ── Constants ─────────────────────────────────────────────────────────────────
MAX_RANGE_MILES   = 500
MPG               = 10
SAMPLE_INTERVAL   = 20      # miles between sampled waypoints
OSRM_BASE         = "https://router.project-osrm.org/route/v1/driving"
NOMINATIM_SEARCH  = "https://nominatim.openstreetmap.org/search"
CENSUS_GEOCODE    = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"

_nom_lock  = threading.Lock()
_last_nom  = 0.0
_geo_cache: dict = {}   # address → (lat, lon)
_state_cache: dict = {} # (rounded_lat, rounded_lon) → state code


# ── Geocoding ─────────────────────────────────────────────────────────────────
def geocode_address(address: str) -> tuple:
    """
    Resolve a US address to (lat, lon).
    1. In-process cache (instant).
    2. Nominatim — up to 3 attempts with exponential backoff.
    3. US Census Bureau geocoder — free, no key, very reliable.
    """
    key = address.strip().lower()
    if key in _geo_cache:
        return _geo_cache[key]

    result = _geocode_nominatim(address) or _geocode_census(address)
    if result is None:
        raise ValueError(
            f"Could not geocode '{address}'. "
            "Use a specific US city/state, e.g. 'Miami, FL'."
        )
    _geo_cache[key] = result
    return result


def _geocode_nominatim(address: str) -> Optional[tuple]:
    """Nominatim with up to 3 retries and exponential backoff on 5xx/429."""
    params = {"q": address.strip() + ", USA", "format": "json",
               "limit": 1, "countrycodes": "us"}
    headers = {"User-Agent": "FuelRouteApp/1.0 (route-planner)"}
    for attempt in range(3):
        _nom_throttle()
        try:
            resp = requests.get(NOMINATIM_SEARCH, params=params,
                                headers=headers, timeout=10)
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            resp.raise_for_status()
            results = resp.json()
            if results:
                return float(results[0]["lat"]), float(results[0]["lon"])
            return None
        except requests.RequestException:
            time.sleep(2 ** attempt)
    return None


def _geocode_census(address: str) -> Optional[tuple]:
    """US Census Bureau geocoder — free, no API key required."""
    try:
        resp = requests.get(
            CENSUS_GEOCODE,
            params={"address": address.strip(),
                    "benchmark": "Public_AR_Current", "format": "json"},
            headers={"User-Agent": "FuelRouteApp/1.0"},
            timeout=12,
        )
        resp.raise_for_status()
        matches = resp.json().get("result", {}).get("addressMatches", [])
        if matches:
            c = matches[0]["coordinates"]
            return float(c["y"]), float(c["x"])
    except Exception:
        pass
    return None


def _nom_throttle():
    global _last_nom
    with _nom_lock:
        elapsed = time.monotonic() - _last_nom
        if elapsed < 1.05:
            time.sleep(1.05 - elapsed)
        _last_nom = time.monotonic()


# ── State bounding-box lookup (zero network calls) ────────────────────────────
_STATE_BBOXES = [
    ("ME", 42.9, 47.5, -71.1, -66.9), ("NH", 42.7, 45.3, -72.6, -70.6),
    ("VT", 42.7, 45.0, -73.4, -71.5), ("MA", 41.2, 42.9, -73.5, -69.9),
    ("RI", 41.1, 42.0, -71.9, -71.1), ("CT", 40.9, 42.1, -73.7, -71.8),
    ("NY", 40.5, 45.0, -79.8, -71.9), ("NJ", 38.9, 41.4, -75.6, -73.9),
    ("PA", 39.7, 42.3, -80.5, -74.7), ("DE", 38.4, 39.8, -75.8, -75.0),
    ("MD", 37.9, 39.7, -79.5, -75.0), ("DC", 38.8, 39.0, -77.1, -76.9),
    ("VA", 36.5, 39.5, -83.7, -75.2), ("WV", 37.2, 40.6, -82.6, -77.7),
    ("NC", 33.8, 36.6, -84.3, -75.5), ("SC", 32.0, 35.2, -83.4, -78.5),
    ("GA", 30.4, 35.0, -85.6, -80.8), ("FL", 24.4, 31.0, -87.6, -80.0),
    ("AL", 30.2, 35.0, -88.5, -84.9), ("MS", 30.2, 35.0, -91.7, -88.1),
    ("TN", 34.9, 36.7, -90.3, -81.6), ("KY", 36.5, 39.1, -89.6, -81.9),
    ("OH", 38.4, 42.0, -84.8, -80.5), ("IN", 37.8, 41.8, -88.1, -84.8),
    ("MI", 41.7, 48.3, -90.4, -82.4), ("WI", 42.5, 47.1, -92.9, -86.8),
    ("IL", 36.9, 42.5, -91.5, -87.0), ("MN", 43.5, 49.4, -97.2, -89.5),
    ("IA", 40.4, 43.5, -96.6, -90.1), ("MO", 36.0, 40.6, -95.8, -89.1),
    ("AR", 33.0, 36.5, -94.6, -89.6), ("LA", 28.9, 33.0, -94.0, -88.8),
    ("TX", 25.8, 36.5, -106.6, -93.5), ("OK", 33.6, 37.0, -103.0, -94.4),
    ("KS", 37.0, 40.0, -102.1, -94.6), ("NE", 40.0, 43.0, -104.1, -95.3),
    ("SD", 42.5, 45.9, -104.1, -96.4), ("ND", 45.9, 49.0, -104.1, -96.6),
    ("MT", 44.4, 49.0, -116.0, -104.0), ("WY", 41.0, 45.0, -111.1, -104.1),
    ("CO", 37.0, 41.0, -109.1, -102.0), ("NM", 31.3, 37.0, -109.1, -103.0),
    ("AZ", 31.3, 37.0, -114.8, -109.0), ("UT", 37.0, 42.0, -114.1, -109.0),
    ("NV", 35.0, 42.0, -120.0, -114.0), ("ID", 42.0, 49.0, -117.2, -111.0),
    ("WA", 45.5, 49.0, -124.7, -116.9), ("OR", 42.0, 46.3, -124.6, -116.5),
    ("CA", 32.5, 42.0, -124.4, -114.1),
]


def _coord_to_state(lat: float, lon: float) -> str:
    result = ""
    for state, min_lat, max_lat, min_lon, max_lon in _STATE_BBOXES:
        if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
            result = state
    return result


def _state_bucket(lat: float, lon: float) -> tuple:
    return (round(lat, 1), round(lon, 1))


def get_state_at(lat: float, lon: float) -> str:
    bucket = _state_bucket(lat, lon)
    if bucket not in _state_cache:
        _state_cache[bucket] = _coord_to_state(lat, lon)
    return _state_cache[bucket]


# ── OSRM routing ──────────────────────────────────────────────────────────────
def decode_polyline(encoded: str) -> list:
    coords, idx, lat, lng = [], 0, 0, 0
    while idx < len(encoded):
        for is_lng in (False, True):
            result, shift, b = 0, 0, 0x20
            while b >= 0x20:
                b = ord(encoded[idx]) - 63
                idx += 1
                result |= (b & 0x1F) << shift
                shift += 5
            delta = ~(result >> 1) if result & 1 else result >> 1
            if is_lng: lng += delta
            else:      lat += delta
        coords.append((lat / 1e5, lng / 1e5))
    return coords


def fetch_route(start_lat, start_lon, end_lat, end_lon) -> dict:
    """Single OSRM call. Returns route metadata + decoded/sampled waypoints."""
    url = f"{OSRM_BASE}/{start_lon},{start_lat};{end_lon},{end_lat}"
    resp = requests.get(
        url,
        params={"overview": "full", "geometries": "polyline",
                "steps": "false", "annotations": "false"},
        headers={"User-Agent": "FuelRouteApp/1.0"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != "Ok":
        raise ValueError(f"OSRM: {data.get('message', 'routing failed')}")

    route = data["routes"][0]
    distance_miles = route["distance"] / 1609.344
    all_coords = decode_polyline(route["geometry"])
    sampled = _sample_polyline(all_coords, SAMPLE_INTERVAL)

    return {
        "distance_miles": distance_miles,
        "duration_seconds": route["duration"],
        "polyline": route["geometry"],
        "all_coords": all_coords,
        "waypoints": sampled,
    }


def _sample_polyline(coords: list, interval: float) -> list:
    if not coords:
        return []
    out = [coords[0]]
    acc = 0.0
    for i in range(1, len(coords)):
        acc += haversine_miles(*coords[i-1], *coords[i])
        if acc >= interval:
            out.append(coords[i])
            acc = 0.0
    if coords[-1] != out[-1]:
        out.append(coords[-1])
    return out


def cum_distances(coords: list) -> list:
    d = [0.0]
    for i in range(1, len(coords)):
        d.append(d[-1] + haversine_miles(*coords[i-1], *coords[i]))
    return d


# ── Greedy fuel-stop planner (zero station geocoding) ─────────────────────────
def plan_fuel_stops(waypoints: list, total_distance: float,
                    stations_by_state: dict) -> dict:
    """
    Greedy algorithm — no station geocoding required.

    Each waypoint is labeled with its US state (instant bounding-box lookup).
    In the sweet-spot window (60–100% of tank range), we collect all states
    present and pick the cheapest station from any of those states.
    The stop's map coordinates = the route waypoint where we decided to stop.

    This eliminates all geocoding of station cities, making the planner
    run in milliseconds regardless of cache state.
    """
    cum = cum_distances(waypoints)
    n = len(waypoints)

    # Label every waypoint with its state (instant, no HTTP)
    wp_states = [get_state_at(lat, lon) for lat, lon in waypoints]

    stops = []
    current_idx = 0
    tank_miles  = MAX_RANGE_MILES   # start full

    while True:
        cur_dist  = cum[current_idx]
        remaining = total_distance - cur_dist

        if tank_miles >= remaining:
            break   # destination reachable on current tank

        max_reach = cur_dist + tank_miles

        # All waypoints reachable on current tank
        reachable = [i for i in range(current_idx + 1, n) if cum[i] <= max_reach]
        if not reachable:
            break

        # Sweet-spot: prefer stopping after 60% of range
        sweet_start = cur_dist + MAX_RANGE_MILES * 0.60
        sweet = [i for i in reachable if cum[i] >= sweet_start]
        candidates = sweet if sweet else reachable

        # Collect states present in the candidate window
        candidate_states = {wp_states[i] for i in candidates if wp_states[i] in US_STATES}

        # Find cheapest station across all candidate states
        best_station = None
        best_price   = float("inf")
        best_state   = ""
        for state in candidate_states:
            for s in stations_by_state.get(state, []):
                if s.price < best_price:
                    best_price   = s.price
                    best_station = s
                    best_state   = state

        if best_station is None:
            # No station data for these states — advance to farthest reachable
            current_idx = reachable[-1]
            continue

        # Pick the waypoint in the sweet spot that matches the best state,
        # or fall back to the farthest sweet-spot waypoint
        stop_idx = next(
            (i for i in reversed(candidates) if wp_states[i] == best_state),
            candidates[-1]
        )

        dist_to_stop = cum[stop_idx] - cur_dist
        gallons_used = dist_to_stop / MPG

        stops.append({
            "lat": round(waypoints[stop_idx][0], 6),
            "lon": round(waypoints[stop_idx][1], 6),
            "name": best_station.name,
            "address": best_station.address,
            "city": best_station.city,
            "state": best_station.state,
            "price_per_gallon": round(best_station.price, 3),
            "gallons_to_fill": round(gallons_used, 2),
            "fuel_cost": round(gallons_used * best_station.price, 2),
            "miles_from_start": round(cum[stop_idx], 1),
            "miles_driven_since_last": round(dist_to_stop, 1),
        })

        tank_miles  = MAX_RANGE_MILES   # refilled
        current_idx = stop_idx

    # ── Cost calculation ──────────────────────────────────────────────────────
    # Find cheapest station near origin state for the first leg
    origin_state = wp_states[0] if wp_states else ""
    origin_price = _best_price_in_state(stations_by_state, origin_state, fallback=3.20)

    total_cost = 0.0
    seg_starts = [0.0]          + [s["miles_from_start"] for s in stops]
    seg_ends   = [s["miles_from_start"] for s in stops] + [total_distance]
    seg_prices = [origin_price] + [s["price_per_gallon"] for s in stops]

    for i, (seg_s, seg_e, price) in enumerate(zip(seg_starts, seg_ends, seg_prices)):
        miles    = seg_e - seg_s
        gallons  = miles / MPG
        cost     = gallons * price
        total_cost += cost
        if i < len(stops):
            stops[i]["gallons_to_fill"] = round(gallons, 2)
            stops[i]["fuel_cost"]       = round(cost, 2)

    return {
        "fuel_stops": stops,
        "total_fuel_cost": round(total_cost, 2),
        "total_gallons": round(total_distance / MPG, 2),
        "origin_price_per_gallon": round(origin_price, 3),
        "mpg": MPG,
        "max_range_miles": MAX_RANGE_MILES,
        "states_traversed": sorted({s for s in wp_states if s in US_STATES}),
    }


def _best_price_in_state(stations_by_state: dict, state: str,
                          fallback: float = 3.20) -> float:
    stations = stations_by_state.get(state, [])
    if stations:
        return min(s.price for s in stations)
    return fallback
