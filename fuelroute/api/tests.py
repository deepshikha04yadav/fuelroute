"""
Tests for the FuelRoute API.
External APIs (Nominatim, OSRM) are fully mocked — tests run offline.
"""
import json
import os
import unittest
from unittest.mock import patch, MagicMock, call

import django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fuelroute.settings")
django.setup()

from django.test import TestCase, RequestFactory
from api.fuel_data import haversine_miles, find_stations_near_point, Station, load_stations
from api.routing import decode_polyline, cum_distances, _sample_polyline
from api.views import RouteView, HealthView


# ── Polyline helpers ──────────────────────────────────────────────────────────
def make_coords(lat1, lon1, lat2, lon2, n=50):
    return [(lat1 + (lat2-lat1)*i/(n-1), lon1 + (lon2-lon1)*i/(n-1)) for i in range(n)]


def encode_polyline(coords):
    out, prev_lat, prev_lon = [], 0, 0
    for lat, lon in coords:
        for cur, prev in [(lat, prev_lat), (lon, prev_lon)]:
            val = int(round((cur-prev)*1e5))
            val = ~(val<<1) if val < 0 else val<<1
            while val >= 0x20:
                out.append(chr((0x20|(val&0x1F))+63))
                val >>= 5
            out.append(chr(val+63))
        prev_lat, prev_lon = lat, lon
    return "".join(out)


CHICAGO, LA = (41.8781, -87.6298), (34.0549, -118.2426)
MOCK_COORDS = make_coords(*CHICAGO, *LA, n=200)
MOCK_POLY = encode_polyline(MOCK_COORDS)


# ── Unit tests ────────────────────────────────────────────────────────────────
class TestHaversine(TestCase):
    def test_chicago_la(self):
        self.assertAlmostEqual(haversine_miles(41.8781,-87.6298,34.0549,-118.2426), 1740.0, delta=15)
    def test_same_point(self):
        self.assertAlmostEqual(haversine_miles(40.0,-90.0,40.0,-90.0), 0.0, places=5)
    def test_one_degree_lat(self):
        self.assertAlmostEqual(haversine_miles(40.0,-90.0,41.0,-90.0), 69.0, delta=2)


class TestDecodePolyline(TestCase):
    def test_round_trip(self):
        orig = [(41.87,-87.63),(39.09,-94.58),(34.05,-118.24)]
        dec = decode_polyline(encode_polyline(orig))
        for (la,lo),(ld,lod) in zip(orig,dec):
            self.assertAlmostEqual(la,ld,places=4)
            self.assertAlmostEqual(lo,lod,places=4)


class TestCumDistances(TestCase):
    def test_monotonic_and_correct(self):
        coords = make_coords(*CHICAGO, *LA, n=50)
        cum = cum_distances(coords)
        self.assertEqual(cum[0], 0.0)
        for i in range(1, len(cum)):
            self.assertGreater(cum[i], cum[i-1])
        self.assertAlmostEqual(cum[-1], 1740.0, delta=40)


class TestSamplePolyline(TestCase):
    def test_last_point_included(self):
        coords = make_coords(*CHICAGO, *LA, n=300)
        sampled = _sample_polyline(coords, 50)
        self.assertEqual(sampled[-1], coords[-1])
    def test_reasonable_count(self):
        sampled = _sample_polyline(make_coords(*CHICAGO, *LA, n=300), 50)
        self.assertGreater(len(sampled), 20)
        self.assertLess(len(sampled), 60)


class TestFindStationsNear(TestCase):
    def _st(self, lat, lon, price):
        return Station("1","Test","","City","TX",price,lat,lon)
    def test_within_radius(self):
        near = find_stations_near_point([self._st(41.87,-87.63,3.20), self._st(34.05,-118.24,4.50)], 41.87,-87.63,50)
        self.assertEqual(len(near),1); self.assertEqual(near[0].price,3.20)
    def test_sorted_cheapest_first(self):
        near = find_stations_near_point([self._st(41.87,-87.63,3.50),self._st(41.88,-87.64,3.10)],41.87,-87.63,10)
        self.assertEqual(near[0].price,3.10)
    def test_ignores_ungeocoded(self):
        near = find_stations_near_point([self._st(41.87,-87.63,3.20),Station("2","X","","X","TX",2.50)],41.87,-87.63,100)
        self.assertEqual(len(near),1)


class TestLoadStations(TestCase):
    def test_us_only(self):
        s = load_stations()
        self.assertNotIn("AB",s); self.assertIn("TX",s)
    def test_dedup(self):
        all_s = [s for lst in load_stations().values() for s in lst]
        m = [s for s in all_s if s.opis_id=="105"]
        self.assertEqual(len(m),1)
        self.assertAlmostEqual(m[0].price,3.269,places=2)
    def test_price_range(self):
        prices = [s.price for lst in load_stations().values() for s in lst]
        self.assertGreater(min(prices),2.0); self.assertLess(max(prices),7.0)


# ── Integration tests with fully mocked HTTP ──────────────────────────────────
class TestRouteView(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        from api.routing import _state_cache, _state_bucket, cum_distances
        from api.apps import FuelrouteApiConfig

        # Pre-fill state cache for all mock route waypoints
        for lat, lon in MOCK_COORDS[::3]:
            bucket = _state_bucket(lat, lon)
            if lon > -100:   _state_cache[bucket] = "IL"
            elif lon > -104: _state_cache[bucket] = "OK"
            elif lon > -110: _state_cache[bucket] = "TX"
            elif lon > -114: _state_cache[bucket] = "NM"
            else:            _state_cache[bucket] = "CA"

        # Place stations directly ON the route at ~100-mile anchors so
        # find_stations_near_point always finds them (no HTTP needed)
        cum = cum_distances(MOCK_COORDS)
        milestones = [100,200,300,400,500,600,700,800,900,1000,1100,1200,1300,1400,1500,1600,1700]
        anchors = [MOCK_COORDS[min(range(len(cum)), key=lambda i: abs(cum[i]-m))] for m in milestones]

        route_states = ["IL","OK","TX","NM","CA"]
        all_stations = []
        for s in route_states:
            all_stations.extend(FuelrouteApiConfig.stations_by_state.get(s, []))

        for i, station in enumerate(all_stations):
            anchor = anchors[i % len(anchors)]
            station.lat = anchor[0] + (i * 0.0001)
            station.lon = anchor[1] + (i * 0.0001)

    def _mock_get(self, url, **kwargs):
        r = MagicMock()
        r.raise_for_status = MagicMock()
        if "nominatim" in url:
            q = kwargs.get("params",{}).get("q","")
            if "chicago" in q.lower():
                r.json.return_value = [{"lat":"41.8781","lon":"-87.6298","display_name":"Chicago"}]
            else:
                r.json.return_value = [{"lat":"34.0549","lon":"-118.2426","display_name":"Los Angeles"}]
        else:
            r.json.return_value = {"code":"Ok","routes":[{"distance":1740*1609.344,"duration":90000,"geometry":MOCK_POLY}]}
        return r

    @patch("api.routing.requests.get")
    def test_successful_post(self, mock_get):
        mock_get.side_effect = self._mock_get
        req = self.factory.post("/api/route/",
            data=json.dumps({"start":"Chicago, IL","end":"Los Angeles, CA"}),
            content_type="application/json")
        resp = RouteView.as_view()(req)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertIn("fuel_stops", data)
        self.assertAlmostEqual(data["route"]["distance_miles"], 1740.0, delta=50)
        self.assertGreaterEqual(data["summary"]["num_fuel_stops"], 3)
        self.assertGreater(data["summary"]["total_fuel_cost"], 400)
        self.assertLess(data["summary"]["total_fuel_cost"], 900)

    @patch("api.routing.requests.get")
    def test_successful_get(self, mock_get):
        mock_get.side_effect = self._mock_get
        req = self.factory.get("/api/route/", {"start":"Chicago, IL","end":"Los Angeles, CA"})
        resp = RouteView.as_view()(req)
        self.assertEqual(resp.status_code, 200)

    def test_missing_start_400(self):
        req = self.factory.post("/api/route/",
            data=json.dumps({"end":"Los Angeles, CA"}), content_type="application/json")
        self.assertEqual(RouteView.as_view()(req).status_code, 400)

    def test_missing_end_400(self):
        req = self.factory.post("/api/route/",
            data=json.dumps({"start":"Chicago, IL"}), content_type="application/json")
        self.assertEqual(RouteView.as_view()(req).status_code, 400)

    def test_invalid_json_400(self):
        req = self.factory.post("/api/route/", data="{{bad", content_type="application/json")
        self.assertEqual(RouteView.as_view()(req).status_code, 400)

    @patch("api.routing.requests.get")
    def test_fuel_stop_fields(self, mock_get):
        mock_get.side_effect = self._mock_get
        req = self.factory.post("/api/route/",
            data=json.dumps({"start":"Chicago, IL","end":"Los Angeles, CA"}),
            content_type="application/json")
        data = json.loads(RouteView.as_view()(req).content)
        for stop in data["fuel_stops"]:
            for f in ("lat","lon","name","city","state","price_per_gallon","fuel_cost","miles_from_start"):
                self.assertIn(f, stop, f"Missing field: {f}")


class TestHealthView(TestCase):
    def test_ok(self):
        req = RequestFactory().get("/api/health/")
        data = json.loads(HealthView.as_view()(req).content)
        self.assertEqual(data["status"], "ok")
        self.assertGreater(data["stations_loaded"], 6000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
