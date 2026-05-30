from __future__ import annotations
from dataclasses import dataclass, field
from typing import List, Dict
import json


@dataclass
class Segment:
    from_stop: str
    to_stop: str
    distance_km: float


@dataclass
class Route:
    stops: List[str]              # ordered from terminal A to terminal B
    segments: List[Segment]       # in stops order (A→B direction)
    charging_stations: List[str]  # stops that have chargers (subset of stops)


@dataclass
class Physics:
    battery_range_km: float = 240.0
    charge_time_min: float = 25.0
    speed_kmh: float = 60.0


@dataclass
class StationConfig:
    charger_count: int = 1


@dataclass
class Weights:
    individual: float = 1.0   # penalise long waits for any single bus
    operator: float = 1.0     # penalise uneven delays within an operator's fleet
    overall: float = 1.0      # penalise excess travel time across the whole network


@dataclass
class Bus:
    id: str
    operator: str
    origin: str          # terminal stop the bus departs from
    departure_time: int  # minutes from midnight


@dataclass
class Scenario:
    id: str
    name: str
    description: str
    route: Route
    physics: Physics
    stations: Dict[str, StationConfig]
    weights: Weights
    buses: List[Bus]


# ── helpers ──────────────────────────────────────────────────────────────────

def parse_time(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def format_time(minutes: float) -> str:
    total = int(round(minutes))
    h, m = divmod(total, 60)
    return f"{h:02d}:{m:02d}"


def load_scenario(path: str) -> Scenario:
    with open(path) as f:
        d = json.load(f)

    route_d = d["route"]
    route = Route(
        stops=route_d["stops"],
        segments=[Segment(**s) for s in route_d["segments"]],
        charging_stations=route_d["charging_stations"],
    )

    phys_d = d.get("physics", {})
    physics = Physics(
        battery_range_km=phys_d.get("battery_range_km", 240.0),
        charge_time_min=phys_d.get("charge_time_min", 25.0),
        speed_kmh=phys_d.get("speed_kmh", 60.0),
    )

    stations = {
        k: StationConfig(charger_count=v.get("charger_count", 1))
        for k, v in d["stations"].items()
    }

    w_d = d.get("weights", {})
    weights = Weights(
        individual=w_d.get("individual", 1.0),
        operator=w_d.get("operator", 1.0),
        overall=w_d.get("overall", 1.0),
    )

    buses = [
        Bus(
            id=b["id"],
            operator=b["operator"],
            origin=b["origin"],
            departure_time=parse_time(b["departure_time"]),
        )
        for b in d["buses"]
    ]

    return Scenario(
        id=d["id"],
        name=d["name"],
        description=d["description"],
        route=route,
        physics=physics,
        stations=stations,
        weights=weights,
        buses=buses,
    )
