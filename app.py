import json
from pathlib import Path

import pandas as pd
import streamlit as st

from models import format_time, load_scenario
from scheduler import Scheduler

st.set_page_config(page_title="Bus Charging Scheduler", layout="wide")
st.title("Bus Charging Scheduler")

# ── scenario selection ───────────────────────────────────────────────────────

scenario_dir = Path(__file__).parent / "scenarios"
scenario_files = sorted(scenario_dir.glob("scenario_*.json"))

if not scenario_files:
    st.error("No scenario files found in scenarios/")
    st.stop()

name_to_file: dict = {}
for f in scenario_files:
    with open(f) as fp:
        meta = json.load(fp)
    name_to_file[meta["name"]] = f

selected_name = st.selectbox("Select Scenario", list(name_to_file.keys()))
scenario = load_scenario(str(name_to_file[selected_name]))
result = Scheduler(scenario).schedule()

# ── tabs ─────────────────────────────────────────────────────────────────────

tab_input, tab_buses, tab_stations = st.tabs(
    ["Scenario Input", "Per-Bus Timetable", "Per-Station View"]
)

# ── tab 1: scenario input ────────────────────────────────────────────────────

with tab_input:
    st.markdown(f"**{scenario.description}**")
    st.divider()

    col_route, col_meta, col_stations_cfg = st.columns([2, 1, 1])

    with col_route:
        st.markdown("##### Route segments")
        seg_rows = [
            {
                "From": s.from_stop,
                "To": s.to_stop,
                "Distance (km)": int(s.distance_km),
                "Travel time (min)": int((s.distance_km / scenario.physics.speed_kmh) * 60),
            }
            for s in scenario.route.segments
        ]
        st.dataframe(pd.DataFrame(seg_rows), hide_index=True, use_container_width=True)

    with col_meta:
        st.markdown("##### Physics")
        st.write(f"Battery range: **{int(scenario.physics.battery_range_km)} km**")
        st.write(f"Charge time: **{int(scenario.physics.charge_time_min)} min** (always to full)")
        st.write(f"Speed: **{int(scenario.physics.speed_kmh)} km/h**")

        st.markdown("##### Weights")
        st.write(f"Individual: **{scenario.weights.individual}**")
        st.write(f"Operator: **{scenario.weights.operator}**")
        st.write(f"Overall: **{scenario.weights.overall}**")

    with col_stations_cfg:
        st.markdown("##### Charging stations")
        for name, cfg in scenario.stations.items():
            charger_label = "charger" if cfg.charger_count == 1 else "chargers"
            st.write(f"**{name}** — {cfg.charger_count} {charger_label}")

    st.divider()
    st.markdown("##### Departure schedule")

    def _direction_label(bus) -> str:
        stops = scenario.route.stops
        dest = stops[-1] if bus.origin == stops[0] else stops[0]
        return f"{bus.origin} → {dest}"

    bus_rows = [
        {
            "Bus ID": b.id,
            "Operator": b.operator.upper(),
            "Direction": _direction_label(b),
            "Departure": format_time(b.departure_time),
        }
        for b in sorted(scenario.buses, key=lambda x: x.departure_time)
    ]
    st.dataframe(pd.DataFrame(bus_rows), hide_index=True, use_container_width=True)

# ── tab 2: per-bus timetable ─────────────────────────────────────────────────

with tab_buses:
    st.markdown("Each row shows one charging stop.  **Wait** is time spent queuing for a free charger.")

    for tl in result.bus_timelines:
        label = (
            f"{tl.bus_id}  |  {tl.operator.upper()}  |  "
            f"{tl.origin} → {tl.destination}  |  "
            f"dep {format_time(tl.departure_time)}  →  arr {format_time(tl.arrival_time)}  |  "
            f"total wait {int(tl.total_wait)} min"
        )
        with st.expander(label):
            if tl.charge_events:
                rows = [
                    {
                        "Station": ev.station,
                        "Arrival": format_time(ev.arrival_time),
                        "Wait (min)": int(ev.wait_time),
                        "Charge start": format_time(ev.charge_start),
                        "Charge end": format_time(ev.charge_end),
                    }
                    for ev in tl.charge_events
                ]
                st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
            else:
                st.write("No charging stops (should not happen for a 540 km trip).")

            col_a, col_b, col_c = st.columns(3)
            col_a.metric("Stations used", ", ".join(tl.stations_used))
            col_b.metric("Total wait", f"{int(tl.total_wait)} min")
            col_c.metric("Final arrival", format_time(tl.arrival_time))

# ── tab 3: per-station view ───────────────────────────────────────────────────

with tab_stations:
    st.markdown("Buses listed in the order they used each charger.")
    station_cols = st.columns(len(scenario.stations))

    for col, (station, bookings) in zip(station_cols, result.station_orders.items()):
        with col:
            st.markdown(f"#### Station {station}")
            cfg = scenario.stations[station]
            st.caption(f"{cfg.charger_count} charger(s)")
            if bookings:
                rows = [
                    {
                        "#": i + 1,
                        "Bus": bus_id,
                        "Start": format_time(start),
                        "End": format_time(end),
                        "Wait (min)": int(
                            next(
                                ev.wait_time
                                for tl in result.bus_timelines
                                for ev in tl.charge_events
                                if tl.bus_id == bus_id and ev.station == station
                            )
                        ),
                    }
                    for i, (bus_id, start, end) in enumerate(bookings)
                ]
                st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
            else:
                st.write("No buses charged here.")
