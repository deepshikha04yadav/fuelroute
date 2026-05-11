import csv
import math
import os
from dataclasses import dataclass
from collections import defaultdict
from typing import Optional

US_STATES = {
    "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA",
    "HI","ID","IL","IN","IA","KS","KY","LA","ME","MD",
    "MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ",
    "NM","NY","NC","ND","OH","OK","OR","PA","RI","SC",
    "SD","TN","TX","UT","VT","VA","WA","WV","WI","WY","DC",
}

DATA_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(DATA_DIR, "fuel-prices.csv")


@dataclass
class Station:
    opis_id: str
    name: str
    address: str
    city: str
    state: str
    price: float
    lat: Optional[float] = None
    lon: Optional[float] = None

    @property
    def geocoded(self) -> bool:
        return self.lat is not None and self.lon is not None


def load_stations(csv_path: str = CSV_PATH) -> dict:
    """
    Returns {state: [Station, ...]} for US states only.
    Duplicate OPIS IDs → cheapest price kept.
    """
    best: dict[str, Station] = {}

    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            state = row["State"].strip().upper()
            if state not in US_STATES:
                continue
            opis_id = row["OPIS Truckstop ID"].strip()
            try:
                price = float(row["Retail Price"])
            except ValueError:
                continue
            if opis_id not in best or price < best[opis_id].price:
                best[opis_id] = Station(
                    opis_id=opis_id,
                    name=row["Truckstop Name"].strip(),
                    address=row["Address"].strip(),
                    city=row["City"].strip(),
                    state=state,
                    price=price,
                )

    by_state: dict = defaultdict(list)
    for station in best.values():
        by_state[station.state].append(station)
    return dict(by_state)


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    EARTH_R = 3958.8
    rlat1, rlon1, rlat2, rlon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    a = (math.sin((rlat2-rlat1)/2)**2
         + math.cos(rlat1)*math.cos(rlat2)*math.sin((rlon2-rlon1)/2)**2)
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def find_stations_near_point(stations: list, lat: float, lon: float,
                              radius_miles: float = 30.0) -> list:
    """Return geocoded stations within radius_miles, sorted cheapest first."""
    nearby = [s for s in stations
              if s.geocoded and haversine_miles(lat, lon, s.lat, s.lon) <= radius_miles]
    return sorted(nearby, key=lambda s: s.price)