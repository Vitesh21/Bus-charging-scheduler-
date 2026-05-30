# Architecture

## Scheduling approach: interval-based greedy simulation with pluggable scoring rules

### Why this approach

The problem has two entangled decisions: *which stations* a bus charges at, and *in what order* buses queue at each station. A pure constraint solver (OR-Tools, PuLP) would give a globally optimal answer but makes adding new rule types hard — you'd rewrite the objective function every time. A pure FCFS (first-come first-served) queue is simple but ignores operator equity and network-level concerns entirely.

The chosen approach is a **weighted greedy simulation**:

1. Buses are processed in departure-time order (earlier departures have natural priority since they arrive at stations first).
2. For each bus, every valid charging plan (every subset of stations that satisfies the range constraint) is simulated against the current charger state.
3. Each simulated timeline is scored by a *list of independent rule functions*, each multiplied by its weight.
4. The highest-scoring plan is committed. Charger bookings are stored as sorted `(start, end)` intervals so a later-processed bus can still insert itself into an earlier gap — it does not just queue behind whatever was committed last.

**Key properties:**
- Adding a new soft rule = write one function, register it, add a weight key. The engine loop doesn't change.
- Changing a weight = edit one JSON value.
- Growing the world (more buses, stations, operators) = the algorithm's complexity is O(B × P × S log S) where B is bus count, P is valid plans per bus (bounded by 2^stations), S is bookings per charger. All three scale linearly or sub-linearly.

---

## Data structure design

Every scenario is a self-contained JSON file. The schema is designed to hold everything the scheduler and UI need, with no hardcoded assumptions.

```jsonc
{
  "id":          "scenario_1",
  "name":        "...",
  "description": "...",

  "route": {
    "stops": ["Bengaluru", "A", "B", "C", "D", "Kochi"],
    "segments": [
      { "from_stop": "Bengaluru", "to_stop": "A", "distance_km": 100 },
      ...
    ],
    "charging_stations": ["A", "B", "C", "D"]
  },

  "physics": {
    "battery_range_km": 240,
    "charge_time_min":  25,
    "speed_kmh":        60
  },

  "stations": {
    "A": { "charger_count": 1 },
    "B": { "charger_count": 1 },
    ...
  },

  "weights": {
    "individual": 1.0,
    "operator":   1.0,
    "overall":    1.0
  },

  "buses": [
    { "id": "bus-BK-01", "operator": "kpn", "origin": "Bengaluru", "departure_time": "19:00" },
    ...
  ]
}
```

**Design decisions:**
- `route.stops` is an ordered list of all stops (not just charging ones), so the scheduler can derive travel distances for any sub-segment.
- `route.charging_stations` is a subset of stops — adding or removing a station from the scheduling problem is a one-field change.
- `buses[].origin` stores the departure terminal (not a direction enum) so the scheduler supports any number of terminals without code changes.
- `weights` is a flat dict keyed by rule name — adding a new rule is a new key, not a schema change.

---

## Changes anticipated during design — and how the data model handles each

| Change | How the current data model handles it |
|---|---|
| **Add a new charging station** (e.g. station E between D and Kochi) | Add `E` to `route.stops`, add a segment `D→E` and `E→Kochi` in `route.segments`, add `E` to `route.charging_stations`, add `"E": {"charger_count": 1}` to `stations`. No code changes. |
| **Double the chargers at station B** | Change `"charger_count": 2` in `stations.B`. The interval scheduler handles N charger slots natively. |
| **Add a new bus operator** | Add buses with the new `"operator"` string. The operator fairness rule discovers operators dynamically. |
| **Add a priority bus** | Add a `"priority": true` field to the bus in JSON. Write a `rule_priority_bus` function (one function, ~5 lines). Register it. Add the weight key to the scenario. |
| **Change segment distance** (roadwork, re-route) | Edit `distance_km` for the affected segment. All travel times and valid-plan checks derive from this at runtime. |
| **Change travel speed** | Edit `speed_kmh` in `physics`. |
| **Different battery range for a bus fleet** | Add `"battery_range_km"` to individual bus entries; fall back to `physics.battery_range_km` if absent. (One-line change in `load_scenario`.) |
| **Partial charging (not always to full)** | Add `"charge_time_fn"` to station config or bus; replace the fixed `charge_time_min` with a function of current and target SoC. Rule functions can incorporate this. |
| **Multiple routes sharing stations** | Add a `"route_id"` field to each bus; load multiple route definitions. The scheduler already derives everything per-bus from origin/destination. |
| **Time-of-day electricity tariffs** | Add a `"tariff_schedule"` array to station config. Write `rule_energy_cost` that looks up tariff at `charge_start`. Register it. |
| **Driver shift limits** | Add `"shift_end_time"` to bus. Write `rule_driver_shift` as a hard constraint (return `-inf` if `arrival_time > shift_end`). |
| **Reservations / pre-booked slots** | Add `"pre_bookings"` list to station config; load those intervals into `charger_state` before the scheduler runs. |
| **New soft weight** (e.g. "passenger count") | Add `"passenger_load": 1.0` to `weights`, write the rule function. Nothing else. |
| **More buses per scenario** | The scheduler is O(B × P) — doubling buses doubles runtime, which stays sub-second for hundreds of buses. |

---

## How you'd change a weight

Edit the `weights` block in the scenario file:

```json
"weights": {
  "individual": 1.0,
  "operator":   2.0,
  "overall":    1.0
}
```

That's it. The engine reads it at runtime; no code changes anywhere.

## How you'd add a new rule

**Step 1** — write the rule function (one function, ~5 lines):

```python
# scheduler.py

def rule_energy_cost(
    sched: "Scheduler", bus: Bus, tl: BusTimeline, done: List[BusTimeline]
) -> float:
    """Penalise charging during peak-rate hours (e.g. 18:00–22:00 = minutes 1080–1320)."""
    PEAK_START, PEAK_END = 1080, 1320
    penalty = 0.0
    for ev in tl.charge_events:
        overlap = max(0.0, min(ev.charge_end, PEAK_END) - max(ev.charge_start, PEAK_START))
        penalty += overlap
    return -penalty
```

**Step 2** — register it in `RULES`:

```python
RULES: Dict[str, RuleFn] = {
    "individual":   rule_individual_wait,
    "operator":     rule_operator_fairness,
    "overall":      rule_overall_time,
    "energy_cost":  rule_energy_cost,   # new
}
```

**Step 3** — add the weight key to the scenario JSON:

```json
"weights": {
  "individual":  1.0,
  "operator":    1.0,
  "overall":     1.0,
  "energy_cost": 2.0
}
```

Done. The engine loop doesn't change.

---

## Assumptions

1. **Constant speed** — all buses travel at `speed_kmh` with no traffic variation.
2. **Charging always to full** — partial charging is not modelled; every stop adds `charge_time_min` fixed minutes.
3. **Endpoints are not scheduling stations** — Bengaluru and Kochi have unlimited off-schedule chargers that fill buses before departure.
4. **Greedy departure-time ordering** — buses are scheduled in departure-time order. This is fair and practically sensible (earlier departures claim slots first), but it is not globally optimal. A globally optimal solution would require exhaustive search or an ILP, which is overkill for the stated problem size and extensibility requirements.
5. **Interval insertion** — the charger tracker uses a sorted-interval list per charger slot, so a later-processed bus can legally insert itself before an already-committed bus that arrives at the same station much later. This prevents the naive "free_at" tracker from artificially inflating wait times.
6. **Weight ties broken by plan enumeration order** — when two plans score identically, the first one generated by `itertools.combinations` wins. In practice ties are rare.
7. **No real-time replanning** — the scheduler produces a static plan; live delays (breakdowns, traffic) are out of scope.
