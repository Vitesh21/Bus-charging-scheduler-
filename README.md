# Bus Charging Scheduler

A Streamlit app that schedules electric bus charging stops along the Bengaluru → Kochi route.

## Running locally

```bash
pip install -r requirements.txt
streamlit run app.py
```

Open http://localhost:8501, pick a scenario from the dropdown, and explore the tabs.

## Changing a weight

Open the relevant scenario file (e.g. `scenarios/scenario_4.json`) and edit the `weights` block:

```json
"weights": {
  "individual": 1.0,
  "operator": 2.0,
  "overall": 1.0
}
```

That is the only place you need to touch. The engine reads weights at runtime.

## Adding a new rule

**Step 1** — define a rule function in `scheduler.py`:

```python
def rule_priority_bus(
    sched: Scheduler, bus: Bus, tl: BusTimeline, done: list[BusTimeline]
) -> float:
    """Prefer plans that let high-priority buses wait the least."""
    if not getattr(bus, "priority", False):
        return 0.0
    return -tl.total_wait * 2   # double penalty for priority buses
```

**Step 2** — register it in the `RULES` dict at the bottom of the module:

```python
RULES: Dict[str, RuleFn] = {
    "individual": rule_individual_wait,
    "operator":   rule_operator_fairness,
    "overall":    rule_overall_time,
    "priority":   rule_priority_bus,   # <-- add here
}
```

**Step 3** — add the weight key to any scenario JSON that should use it:

```json
"weights": {
  "individual": 1.0,
  "operator":   1.0,
  "overall":    1.0,
  "priority":   3.0
}
```

The engine sums `weight × rule_score` for every key present in `weights` and registered in `RULES`. Unknown keys in the JSON are silently ignored; missing keys default to 0.

## Extending the data model

* **New station** — add the stop to `route.stops`, add the segment to `route.segments`, add to `route.charging_stations`, and add an entry to `stations`. No code changes.
* **Extra chargers** — change `"charger_count": 2` in the station block.
* **New operator** — add buses with the new `"operator"` name. Nothing else changes.
* **Different route** — change the `route` block entirely. The scheduler derives everything from it.

See `ARCHITECTURE.md` for the full list of anticipated changes.
