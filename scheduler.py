"""
Bus Charging Scheduler — core engine.

Design principles
-----------------
* Pluggable rules: a rule is just a function (Scheduler, Bus, BusTimeline, history) → float.
  Adding a new soft rule = write a function, register it, add its weight key to the
  scenario JSON.  No engine changes needed.

* Pluggable weights: all weights live in Scenario.weights (loaded from JSON).
  Changing a weight = edit one value in the scenario file.

* Interval-based charger tracking: each charger slot keeps a sorted list of
  (start, end) bookings.  A new bus finds the earliest gap at or after its arrival,
  so later-processed buses can still insert themselves before earlier-committed buses
  that happen to arrive at the same station much later.

* Greedy simulation: buses are processed in departure-time order.  For each bus every
  valid charging plan is simulated against the current charger state, scored with the
  weighted rules, and the best-scoring plan is committed.  O(B × P × S log S).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Callable, Dict, List, Tuple

from models import Bus, Scenario


# ── output types ─────────────────────────────────────────────────────────────

@dataclass
class ChargeEvent:
    station: str
    arrival_time: float   # minutes from midnight
    wait_time: float      # minutes spent waiting for a free charger
    charge_start: float   # arrival + wait
    charge_end: float     # charge_start + charge_time_min


@dataclass
class BusTimeline:
    bus_id: str
    operator: str
    origin: str
    destination: str
    departure_time: float
    stations_used: List[str]
    charge_events: List[ChargeEvent]
    arrival_time: float   # final arrival at destination
    total_wait: float     # sum of all wait_time values


@dataclass
class ScheduleResult:
    scenario_id: str
    bus_timelines: List[BusTimeline]
    # station → [(bus_id, charge_start, charge_end)] sorted by charge_start
    station_orders: Dict[str, List[Tuple[str, float, float]]]


# ── charger interval helpers ──────────────────────────────────────────────────

# Bookings are stored as sorted [(start, end)] lists per charger slot.
# A "slot" is one physical charger unit; a station with charger_count=2 has 2 slots.
Booking = Tuple[float, float]
ChargerSlots = List[List[Booking]]   # one list of bookings per charger unit


def _earliest_start(bookings: List[Booking], arrival: float, duration: float) -> float:
    """
    Return the earliest time ≥ arrival when a gap of at least `duration` minutes
    is available in the sorted list of (start, end) bookings.
    """
    t = arrival
    for s, e in bookings:          # bookings is kept sorted by start time
        if t + duration <= s:
            break                  # fits in the gap before this booking
        if e > t:
            t = e                  # push past the booking
    return t


def _best_charger_start(slots: ChargerSlots, arrival: float, duration: float) -> Tuple[int, float]:
    """
    Among all charger slots, return (slot_index, charge_start) for the slot
    that offers the earliest available time.
    """
    best_idx, best_start = 0, float("inf")
    for i, bookings in enumerate(slots):
        s = _earliest_start(bookings, arrival, duration)
        if s < best_start:
            best_idx, best_start = i, s
    return best_idx, best_start


def _commit_booking(slots: ChargerSlots, arrival: float, duration: float) -> Tuple[float, float]:
    """
    Commit a booking on the best available charger slot.
    Returns (charge_start, charge_end).
    """
    idx, charge_start = _best_charger_start(slots, arrival, duration)
    charge_end = charge_start + duration
    slots[idx].append((charge_start, charge_end))
    slots[idx].sort()              # keep sorted for future gap searches
    return charge_start, charge_end


# ── rule protocol ─────────────────────────────────────────────────────────────

RuleFn = Callable[["Scheduler", Bus, BusTimeline, List[BusTimeline]], float]


# ── built-in soft rules ───────────────────────────────────────────────────────

def rule_individual_wait(
    sched: "Scheduler", bus: Bus, tl: BusTimeline, done: List[BusTimeline]
) -> float:
    """Penalise total wait time accumulated by this specific bus."""
    return -tl.total_wait


def rule_operator_fairness(
    sched: "Scheduler", bus: Bus, tl: BusTimeline, done: List[BusTimeline]
) -> float:
    """
    Penalise deviation from the operator's fleet average wait time — in either
    direction.  With a high operator weight the scheduler targets equity: all
    buses from the same operator experience similar waits.  This can cause a
    bus to voluntarily accept a slightly longer wait in order to stay close to
    the fleet average — a behaviour that is meaningfully different from the
    individual rule (which always prefers the minimum wait).
    """
    peers = [t for t in done if t.operator == bus.operator]
    if not peers:
        return 0.0
    avg_wait = sum(t.total_wait for t in peers) / len(peers)
    deviation = abs(tl.total_wait - avg_wait)
    return -deviation


def rule_overall_time(
    sched: "Scheduler", bus: Bus, tl: BusTimeline, done: List[BusTimeline]
) -> float:
    """
    Penalise extra time this bus adds to the network beyond the no-wait
    baseline (pure travel time + fixed charge time per stop).
    """
    total_dist = sched.get_total_distance(bus)
    n_charges = len(tl.charge_events)
    baseline = (total_dist / sched.scenario.physics.speed_kmh) * 60.0
    baseline += n_charges * sched.scenario.physics.charge_time_min
    actual = tl.arrival_time - bus.departure_time
    return -(actual - baseline)


# Registry — weight key → rule function.
# To add a new rule: write a RuleFn, add it here, add the weight key to
# Weights (models.py) and to your scenario JSON.  Nothing else changes.
RULES: Dict[str, RuleFn] = {
    "individual": rule_individual_wait,
    "operator": rule_operator_fairness,
    "overall": rule_overall_time,
}


# ── scheduler ────────────────────────────────────────────────────────────────

class Scheduler:
    def __init__(self, scenario: Scenario):
        self.scenario = scenario
        self._seg_dist: Dict[Tuple[str, str], float] = {}
        for seg in scenario.route.segments:
            self._seg_dist[(seg.from_stop, seg.to_stop)] = seg.distance_km
            self._seg_dist[(seg.to_stop, seg.from_stop)] = seg.distance_km

        # Active rule list — (weight_key, fn).  Order does not affect correctness.
        self.active_rules: List[Tuple[str, RuleFn]] = list(RULES.items())

    # ── route helpers ──────────────────────────────────────────────────────

    def get_ordered_stops(self, bus: Bus) -> List[str]:
        stops = self.scenario.route.stops
        return stops[:] if bus.origin == stops[0] else list(reversed(stops))

    def get_cum_dist(self, bus: Bus) -> Dict[str, float]:
        ordered = self.get_ordered_stops(bus)
        cum: Dict[str, float] = {ordered[0]: 0.0}
        for i in range(len(ordered) - 1):
            a, b = ordered[i], ordered[i + 1]
            cum[b] = cum[a] + self._seg_dist[(a, b)]
        return cum

    def get_total_distance(self, bus: Bus) -> float:
        ordered = self.get_ordered_stops(bus)
        return sum(
            self._seg_dist[(ordered[i], ordered[i + 1])]
            for i in range(len(ordered) - 1)
        )

    # ── plan enumeration ───────────────────────────────────────────────────

    def get_valid_plans(self, bus: Bus) -> List[Tuple[str, ...]]:
        """
        All subsets of charging stations that satisfy the range constraint:
        no gap between consecutive charge events (or between origin / destination
        and the nearest charge) may exceed battery_range_km.
        """
        ordered = self.get_ordered_stops(bus)
        cum = self.get_cum_dist(bus)
        terminals = {ordered[0], ordered[-1]}
        available = [
            s for s in ordered
            if s in self.scenario.route.charging_stations and s not in terminals
        ]
        max_range = self.scenario.physics.battery_range_km
        dest = ordered[-1]

        valid: List[Tuple[str, ...]] = []
        for r in range(1, len(available) + 1):
            for subset in combinations(available, r):
                checkpoints = [ordered[0]] + list(subset) + [dest]
                if all(
                    cum[checkpoints[i + 1]] - cum[checkpoints[i]] <= max_range
                    for i in range(len(checkpoints) - 1)
                ):
                    valid.append(subset)

        return valid

    # ── simulation ─────────────────────────────────────────────────────────

    def simulate_timeline(
        self,
        bus: Bus,
        plan: Tuple[str, ...],
        charger_state: Dict[str, ChargerSlots],
    ) -> BusTimeline:
        """
        Compute the exact timeline for a bus following *plan* given the current
        charger_state.  Does NOT mutate charger_state.
        """
        ordered = self.get_ordered_stops(bus)
        cum = self.get_cum_dist(bus)
        phys = self.scenario.physics

        current_time = float(bus.departure_time)
        current_stop = ordered[0]
        charge_events: List[ChargeEvent] = []

        for station in plan:
            dist = cum[station] - cum[current_stop]
            arrival = current_time + (dist / phys.speed_kmh) * 60.0

            _, charge_start = _best_charger_start(
                charger_state[station], arrival, phys.charge_time_min
            )
            wait = charge_start - arrival
            charge_end = charge_start + phys.charge_time_min

            charge_events.append(
                ChargeEvent(
                    station=station,
                    arrival_time=arrival,
                    wait_time=wait,
                    charge_start=charge_start,
                    charge_end=charge_end,
                )
            )
            current_time = charge_end
            current_stop = station

        dest = ordered[-1]
        dist_to_dest = cum[dest] - cum[current_stop]
        final_arrival = current_time + (dist_to_dest / phys.speed_kmh) * 60.0

        return BusTimeline(
            bus_id=bus.id,
            operator=bus.operator,
            origin=ordered[0],
            destination=dest,
            departure_time=float(bus.departure_time),
            stations_used=list(plan),
            charge_events=charge_events,
            arrival_time=final_arrival,
            total_wait=sum(e.wait_time for e in charge_events),
        )

    # ── scoring ────────────────────────────────────────────────────────────

    def score(
        self, bus: Bus, tl: BusTimeline, done: List[BusTimeline]
    ) -> float:
        w = self.scenario.weights
        weight_map = {
            "individual": w.individual,
            "operator": w.operator,
            "overall": w.overall,
        }
        return sum(
            weight_map.get(key, 0.0) * fn(self, bus, tl, done)
            for key, fn in self.active_rules
        )

    # ── main entry point ───────────────────────────────────────────────────

    def schedule(self) -> ScheduleResult:
        scenario = self.scenario

        # charger_state[station][slot_idx] = sorted list of (start, end) bookings
        charger_state: Dict[str, ChargerSlots] = {
            st: [[] for _ in range(cfg.charger_count)]
            for st, cfg in scenario.stations.items()
        }

        station_orders: Dict[str, List[Tuple[str, float, float]]] = {
            st: [] for st in scenario.stations
        }

        done: List[BusTimeline] = []

        for bus in sorted(scenario.buses, key=lambda b: b.departure_time):
            valid_plans = self.get_valid_plans(bus)
            if not valid_plans:
                raise ValueError(
                    f"No valid charging plan for bus {bus.id} — check physics constants"
                )

            best_tl: BusTimeline | None = None
            best_score = float("-inf")

            for plan in valid_plans:
                tl = self.simulate_timeline(bus, plan, charger_state)
                s = self.score(bus, tl, done)
                if best_tl is None or s > best_score:
                    best_score = s
                    best_tl = tl

            # Commit chosen plan — insert bookings into the charger intervals
            for ev in best_tl.charge_events:
                _commit_booking(
                    charger_state[ev.station], ev.arrival_time,
                    scenario.physics.charge_time_min
                )
                station_orders[ev.station].append(
                    (bus.id, ev.charge_start, ev.charge_end)
                )

            done.append(best_tl)

        for st in station_orders:
            station_orders[st].sort(key=lambda x: x[1])

        return ScheduleResult(
            scenario_id=scenario.id,
            bus_timelines=sorted(done, key=lambda t: t.departure_time),
            station_orders=station_orders,
        )
