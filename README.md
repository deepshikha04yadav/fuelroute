# FuelRoute API

A Django REST API that plans fuel-optimal road trips across the USA.

Given a start and end address, the API returns:
- The driving route (encoded polyline + decoded coordinates for map rendering)
- Optimal fuel stops selected from **6,626 real OPIS truckstop locations** with actual retail prices
- Total fuel cost for the trip (assuming 10 MPG, 500-mile max tank range)

---

## Tech Stack

| Component | Choice | Reason |
|---|---|---|
| Framework | Django 5.1 | Latest stable as required |
| Routing API | [OSRM](https://router.project-osrm.org) | Free, no API key, returns full polyline in a single call |
| Geocoding | [Nominatim](https://nominatim.openstreetmap.org) | Free, no key required |
| Geocode cache | SQLite (`geocache.sqlite3`) | Zero-latency repeat requests; persists across server restarts |
| Station data | OPIS CSV (6,626 US truckstops) | Real prices per location |

---

## Setup

```bash
# 1. Clone / extract the project
cd fuelroute

# 2. Install dependencies
pip install django==5.1.8 requests

# 3. Run migrations (only needed for Django admin)
python manage.py migrate

# 4. Start the server
python manage.py runserver
```

The station CSV (`api/fuel-prices.csv`) is bundled in the repo. All 6,626 stations
load into memory at startup in ~0.1 seconds — no database needed for station data.

---

## API Reference

### `POST /api/route/` — Plan a route

**Request body (JSON):**

```json
{
  "start": "Chicago, IL",
  "end":   "Los Angeles, CA"
}
```

You can also use `GET /api/route/?start=Chicago, IL&end=Los Angeles, CA`.

**Response:**

```json
{
  "start": { "address": "Chicago, IL", "lat": 41.8781, "lon": -87.6298 },
  "end":   { "address": "Los Angeles, CA", "lat": 34.0549, "lon": -118.2426 },

  "route": {
    "distance_miles": 2015.3,
    "duration_hours": 29.4,
    "polyline": "...",            // Google-encoded polyline for Leaflet/Google Maps
    "polyline_coords": [          // decoded [(lat,lon),...] thinned to ≤500 points
      [41.878, -87.629], ...
    ]
  },

  "fuel_stops": [
    {
      "lat": 38.88,
      "lon": -99.31,
      "name": "LOVES TRAVEL STOP #441",
      "address": "I-70, EXIT 206",
      "city": "Hays",
      "state": "KS",
      "price_per_gallon": 2.979,
      "gallons_to_fill": 47.3,
      "fuel_cost": 140.90,
      "miles_from_start": 473.1,
      "miles_driven_since_last": 473.1
    },
    ...
  ],

  "summary": {
    "total_fuel_cost": 591.20,
    "total_gallons": 201.5,
    "origin_price_per_gallon": 3.38,
    "mpg": 10,
    "max_range_miles": 500,
    "num_fuel_stops": 3,
    "states_traversed": ["CA", "IL", "KS", "NM", "OK", "TX"]
  },

  "elapsed_seconds": 4.7
}
```

---

### `GET /api/fuel-prices/` — List fuel stations

Returns all stations grouped by state. Optional filter:

```
GET /api/fuel-prices/?state=TX
```

---

### `GET /api/health/` — Health check

```json
{ "status": "ok", "stations_loaded": 6626, "states_covered": 48 }
```

---

## How It Works

### Architecture overview

```
Client Request
     │
     ▼
 1. Geocode start & end via Nominatim (cached)         ~1-2s first time, <1ms cached
     │
     ▼
 2. Single OSRM call → full route polyline + distance  ~0.5-1.5s
     │
     ▼
 3. Decode polyline → sample every 20 miles
     │
     ▼
 4. Reverse-geocode sampled waypoints → identify       ~1s first time, <1ms cached
    US states along the route
     │
     ▼
 5. Geocode truckstop cities in those states           ~1s/state first time, 0s cached
    (SQLite-persisted cache)
     │
     ▼
 6. Greedy fuel-stop selection (pure Python, instant)
     │
     ▼
 JSON response
```

### External API calls per request

| Call | Count | Notes |
|---|---|---|
| Nominatim geocode (start + end) | **2** | Cached after first call |
| OSRM route | **1** | Always exactly 1 |
| Nominatim reverse-geocode (state detection) | **~0–10** | Bucketed cache: 0 after warm-up |
| Nominatim forward-geocode (station cities) | **0–~200** | SQLite-cached; 0 after first route through a state |

**Warm cache (second request for same or overlapping route): ~1–2 total external calls.**

### Fuel stop algorithm (greedy + sweet-spot)

1. Start with a **full 500-mile tank**.
2. At each step, scan ahead for stations reachable on current fuel.
3. Prefer the **"sweet spot"**: stations in the 60–100% range window (drive further before refuelling = more choice, lower average price).
4. Among sweet-spot candidates, pick the **cheapest real station** within 35 miles of the route.
5. Fill up to full, repeat until the destination is reachable.
6. Cost is calculated segment by segment: each segment's fuel is priced at the station where it was purchased.

### Geocode caching

Station city-level geocodes are persisted in `api/geocache.sqlite3`. On a fresh start:
- First request through a new state: geocodes ~50–200 cities at 1 req/s (Nominatim ToS) = 50–200s delay for that state
- Every subsequent request: 0 network calls for station geocoding

**To pre-warm the cache** for common routes, you can run:

```bash
python manage.py shell -c "
from api.apps import FuelrouteApiConfig
from api.fuel_data import geocode_stations_for_states
# Warm all US states (takes ~1 hour due to Nominatim rate limits)
all_states = list(FuelrouteApiConfig.stations_by_state.keys())
geocode_stations_for_states(FuelrouteApiConfig.stations_by_state, all_states)
print('Done')
"
```

---

## Running Tests

```bash
python manage.py test api --verbosity=2
```

**20 tests, ~1.3 seconds.** All external HTTP calls are mocked.

Test coverage:
- `TestHaversine` — great-circle distance calculations
- `TestDecodePolyline` — Google polyline codec round-trip
- `TestCumDistances` — cumulative route distance
- `TestSamplePolyline` — polyline downsampling
- `TestFindStationsNear` — spatial station search
- `TestLoadStations` — CSV loading, deduplication, price validation
- `TestRouteView` — full API integration (mocked OSRM + Nominatim)
- `TestHealthView` — health endpoint

---

## Configuration

All constants are at the top of `api/routing.py`:

```python
MAX_RANGE_MILES = 500       # maximum vehicle range on a full tank
MPG = 10                    # miles per gallon
SAMPLE_INTERVAL_MILES = 20  # polyline sampling density
STATION_SEARCH_RADIUS = 35  # miles off-route to look for stations
```

---

## Project Structure

```
fuelroute/
├── manage.py
├── fuelroute/
│   ├── settings.py
│   └── urls.py
└── api/
    ├── apps.py           # AppConfig: loads station CSV at startup
    ├── fuel_data.py      # Station model, CSV loader, SQLite geocache, spatial search
    ├── routing.py        # OSRM integration, polyline tools, greedy planner
    ├── views.py          # Django views (RouteView, FuelPricesView, HealthView)
    ├── urls.py           # URL patterns
    ├── tests.py          # 20 unit + integration tests
    ├── fuel-prices.csv   # OPIS truckstop data (6,626 US stations)
    └── geocache.sqlite3  # Auto-created: persisted geocode cache
```
