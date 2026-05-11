"""
Django API views.

Endpoints:
  POST /api/route/        — plan a route with fuel stops
  GET  /api/route/        — same, via query params ?start=...&end=...
  GET  /api/fuel-prices/  — list all fuel stations with prices
  GET  /api/health/       — health check
"""
import json
import time

from django.http import JsonResponse
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator

from .routing import geocode_address, fetch_route, plan_fuel_stops
from .apps import FuelrouteApiConfig  # access the preloaded station data


def _stations():
    """Get the globally loaded station index from the AppConfig."""
    return FuelrouteApiConfig.stations_by_state


def _thin(coords: list, max_pts: int = 500) -> list:
    """Thin a coordinate list to at most max_pts points."""
    if len(coords) <= max_pts:
        return coords
    step = len(coords) / max_pts
    out = [coords[int(i * step)] for i in range(max_pts)]
    out.append(coords[-1])
    return out


# ── Route planning endpoint ───────────────────────────────────────────────────
@method_decorator(csrf_exempt, name="dispatch")
class RouteView(View):
    """
    POST body (JSON) or GET query params:
      start  — origin address (e.g. "Chicago, IL")
      end    — destination address (e.g. "Los Angeles, CA")

    Response:
    {
      "start":       { "address", "lat", "lon" },
      "end":         { "address", "lat", "lon" },
      "route":       { "distance_miles", "duration_hours", "polyline",
                       "polyline_coords" (thinned list for map rendering) },
      "fuel_stops":  [{ "lat", "lon", "name", "address", "city", "state",
                        "price_per_gallon", "gallons_to_fill", "fuel_cost",
                        "miles_from_start", "miles_driven_since_last" }, ...],
      "summary":     { "total_fuel_cost", "total_gallons", "mpg",
                       "max_range_miles", "num_fuel_stops",
                       "origin_price_per_gallon", "states_traversed" },
      "elapsed_seconds": float
    }
    """

    def get(self, request, *args, **kwargs):
        return self._handle(
            request.GET.get("start", "").strip(),
            request.GET.get("end", "").strip(),
        )

    def post(self, request, *args, **kwargs):
        start, end = "", ""

        content_type = request.content_type or ""

        if "application/json" in content_type:
            # Raw JSON body: {"start": "...", "end": "..."}
            try:
                body = json.loads(request.body or "{}")
            except (json.JSONDecodeError, ValueError):
                return JsonResponse({"error": "Invalid JSON body."}, status=400)
            start = body.get("start", "").strip()
            end   = body.get("end",   "").strip()

        elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
            # Postman form-data or x-www-form-urlencoded
            try:
                start = request.POST.get("start", "").strip()
                end   = request.POST.get("end",   "").strip()
            except Exception:
                pass

        else:
            # Unknown / missing Content-Type — try JSON first, then form fallback
            try:
                body = json.loads(request.body or "{}")
                start = body.get("start", "").strip()
                end   = body.get("end",   "").strip()
            except (json.JSONDecodeError, ValueError):
                start = request.POST.get("start", "").strip()
                end   = request.POST.get("end",   "").strip()

        # Also accept query params on POST (some clients do this)
        if not start:
            start = request.GET.get("start", "").strip()
        if not end:
            end = request.GET.get("end", "").strip()

        return self._handle(start, end)

    def _handle(self, start: str, end: str):
        t0 = time.perf_counter()

        if not start or not end:
            return JsonResponse(
                {"error": "Both 'start' and 'end' parameters are required."},
                status=400,
            )

        # 1. Geocode addresses (Nominatim, in-process cached)
        try:
            start_lat, start_lon = geocode_address(start)
            end_lat, end_lon = geocode_address(end)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        except Exception as exc:
            return JsonResponse({"error": f"Geocoding failed: {exc}"}, status=502)

        # 2. Fetch route — single OSRM call
        try:
            route = fetch_route(start_lat, start_lon, end_lat, end_lon)
        except Exception as exc:
            return JsonResponse({"error": f"Routing failed: {exc}"}, status=502)

        # 3. Plan fuel stops using real station data
        try:
            plan = plan_fuel_stops(
                waypoints=route["waypoints"],
                total_distance=route["distance_miles"],
                stations_by_state=_stations(),
            )
        except Exception as exc:
            return JsonResponse({"error": f"Fuel planning failed: {exc}"}, status=500)

        elapsed = round(time.perf_counter() - t0, 3)

        return JsonResponse({
            "start": {"address": start, "lat": start_lat, "lon": start_lon},
            "end":   {"address": end,   "lat": end_lat,   "lon": end_lon},
            "route": {
                "distance_miles": round(route["distance_miles"], 1),
                "duration_hours": round(route["duration_seconds"] / 3600, 2),
                "polyline": route["polyline"],
                "polyline_coords": _thin(route["all_coords"], 500),
            },
            "fuel_stops": plan["fuel_stops"],
            "summary": {
                "total_fuel_cost": plan["total_fuel_cost"],
                "total_gallons": plan["total_gallons"],
                "origin_price_per_gallon": plan["origin_price_per_gallon"],
                "mpg": plan["mpg"],
                "max_range_miles": plan["max_range_miles"],
                "num_fuel_stops": len(plan["fuel_stops"]),
                "states_traversed": plan["states_traversed"],
            },
            "elapsed_seconds": elapsed,
        })


# ── Fuel prices endpoint ──────────────────────────────────────────────────────
class FuelPricesView(View):
    """GET /api/fuel-prices/?state=TX  (state optional, returns all if omitted)"""

    def get(self, request):
        state_filter = request.GET.get("state", "").strip().upper()
        all_stations = _stations()

        if state_filter:
            stations = all_stations.get(state_filter, [])
            data = {state_filter: [_fmt_station(s) for s in stations]}
        else:
            data = {
                state: [_fmt_station(s) for s in stns]
                for state, stns in sorted(all_stations.items())
            }

        total = sum(len(v) for v in data.values())
        return JsonResponse({"station_count": total, "stations_by_state": data})


def _fmt_station(s) -> dict:
    return {
        "opis_id": s.opis_id,
        "name": s.name,
        "address": s.address,
        "city": s.city,
        "state": s.state,
        "price_per_gallon": s.price,
    }


# ── Health check ──────────────────────────────────────────────────────────────
class HealthView(View):
    def get(self, request):
        stations = _stations()
        total = sum(len(v) for v in stations.values())
        return JsonResponse({
            "status": "ok",
            "stations_loaded": total,
            "states_covered": len(stations),
        })
