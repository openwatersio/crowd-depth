import contextlib
import inspect
import math
import os
import re
import shutil
import sqlite3
from datetime import date, datetime, timedelta

import duckdb
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_bounds
from rasterio.warp import transform_bounds
from test_grid import LAT0, LON0, T0, at, put, put_dated
from test_ingest import env  # noqa: F401  (a fixture)

from grid import calibrate, catalog, cells, cli, ingest, overlay, ranges, tide
from grid import reference as reference_mod
from grid.catalog import open_store
from grid.objects import LocalObjects

TILE = (LAT0 + 90) * 360 + LON0 + 180


def corrected(env, columns="depth_raw, tide, offset_m, depth"):  # noqa: F811
    return env.query(
        f"""SELECT unique_id, time, {columns} FROM corrected_points_in(
          (SELECT any_value(cell_id) FROM lake.points), [], 0, 10800)
        ORDER BY unique_id, time"""
    )


# Tide


def stations():
    lon, lat = at(5000, 0)
    ok = {"commercial_use": True, "accepted": True, "has_datums": True, "chart_datum": "MLLW"}
    return [
        # Nearer, but licensed for non-commercial use only.
        {"id": "nc", "lon": lon, "lat": lat, **ok, "commercial_use": False},
        {
            "id": "far",
            "lon": lon + 0.2,
            "lat": lat,
            **ok,
            "license": "cc-by-4.0",
            "attribution": "Far station, CC BY 4.0",
        },
        {"id": "unsure", "lon": lon, "lat": lat, **ok, "accepted": False},
        # Levels about its own datum, near mean sea level, would read deeper than chart datum.
        {"id": "stnd", "lon": lon, "lat": lat, **ok, "chart_datum": "STND", "has_datums": False},
        # A lake gauge: its lowest low water is from its level record, not a tide.
        {"id": "lake", "lon": lon, "lat": lat, **ok, "chart_datum": "LLWLT", "diurnal_range": 0.08},
        # Gauge g1's own station, which Slackwater predicts; not open for commercial use.
        {"id": "noaa/g1", "lon": lon + 0.2, "lat": lat + 0.1, **ok, "commercial_use": False},
    ]


def levels(requests):
    """A level rising 1 m a day from 1 m at midnight."""
    return [
        [[t, 1 + (t - r["start"]) / 86400] for t in range(r["start"], r["end"] + 1, r["step"])]
        for r in requests
    ]


def residuals(gauge, month):
    start = datetime.combine(month, datetime.min.time())
    return [(start + timedelta(minutes=6 * i), 0.1) for i in range(31 * 240)]


def test_tide_from_the_nearest_open_station_and_its_gauge(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0), (900, lon, lat, 5.5)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    with open_store(env.store) as con:
        later = date(2027, 1, 1)
        days = tide.build(
            con, stations, lambda: gauges, residuals, levels, version="v1", today=later
        )
        assert days == 1
        # Nothing new to do the second time, once the day is past refetching.
        assert (
            tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=later)
            == 0
        )
    [(station, gauge, gauge_km)] = env.query(
        """SELECT s.station, s.gauge, s.gauge_km FROM lake.tide_cells
        JOIN lake.tide_stations s USING (station_id)"""
    )
    assert (station, gauge) == ("far", "g1")
    [(method, sigma)] = env.query("SELECT DISTINCT method, sigma FROM lake.tide_levels")
    assert method == "observed"
    assert sigma == pytest.approx(math.hypot(tide.OBSERVED_SIGMA, gauge_km * tide.GAUGE_KM_SIGMA))
    # T0 is 18:00, three quarters of the day's rise; 15 minutes later is a level
    # interpolated within its half hour.
    rows = corrected(env)
    assert len(rows) == 2
    for (_, t, raw, h, offset, depth), want in zip(rows, (1.85, 1.85 + 900 / 86400)):
        assert offset is None
        assert h == pytest.approx(want, abs=1e-6)
        assert depth == pytest.approx(raw - want, abs=1e-5)
    # The level's uncertainty widens with the station's distance, and the vessel's
    # offset, not calibrated, adds its own.
    [(km,)] = env.query("SELECT km FROM lake.tide_cells")
    for *_, s in corrected(env, "sigma"):
        want = math.hypot(sigma, km * 0.005, catalog.UNCALIBRATED_SIGMA)
        assert s == pytest.approx(want, rel=1e-5)


def test_no_station_in_reach_leaves_depths_raw(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    # A degree east: about 75 km from "far", past STATION_KM.
    put(env, 2, [(0, lon + 1, lat, 7.0)], "AQM-2")
    env.run("noaa")
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1")
    [(method, sigma)] = env.query("SELECT DISTINCT method, sigma FROM lake.tide_levels")
    assert (method, sigma) == ("predicted", pytest.approx(tide.PREDICTED_SIGMA))
    rows = {u: (raw, h, depth) for u, _, raw, h, _, depth in corrected(env)}
    assert rows["AQM-2"] == (7.0, None, 7.0)
    assert rows["AQM-1"][1] == pytest.approx(1.75)


def test_recent_days_take_a_gauges_late_data_and_mark_their_tiles(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    soon = date(2026, 10, 20)
    with open_store(env.store) as con:
        cells.build(con)
        tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=soon)
        cells.build(con)
        assert cells.changed(con) == [] and cells.settled(con)

        def revised(gauge, month):
            return [(t, r + 0.2) for t, r in residuals(gauge, month)]

        tide.build(con, stations, lambda: gauges, revised, levels, version="v1", today=soon)
        assert cells.changed(con) == [TILE]
        cells.build(con, cells.changed(con))
        cells.done(con, [TILE])
        # Rebuilding the marked tile makes the cells current again.
        assert cells.settled(con)
    [(_, _, _, h, _, _)] = corrected(env)
    assert h == pytest.approx(1.75 + 0.3, abs=1e-6)
    built = env.query("SELECT value FROM lake.store_meta WHERE key = 'cells'")
    with open_store(env.store) as con:
        assert built == [(cells.inputs(con),)]


def test_switching_to_stillwell_takes_every_months_residuals_again(env, monkeypatch):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    later = date(2027, 1, 1)

    def from_stillwell(gauge, month):
        return [(t, r + 0.2) for t, r in residuals(gauge, month)]

    monkeypatch.setattr(tide, "stillwell_residuals", from_stillwell)
    monkeypatch.setattr(tide, "stillwell_version", lambda *a: "v")
    monkeypatch.setattr(tide, "stillwell_digest", lambda *a: "d")
    with open_store(env.store) as con:
        cells.build(con)
        tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=later)
        cells.build(con)
        # Final months aren't fetched again, but a new way to take them is.
        monkeypatch.setenv("GRID_WATER_LEVELS", "stillwell")
        tide.build(con, stations, lambda: gauges, None, levels, version="v1", today=later)
        assert cells.changed(con) == [TILE]
    [(_, _, _, h, _, _)] = corrected(env)
    assert h == pytest.approx(1.75 + 0.3, abs=1e-6)


def test_a_month_stillwell_cant_give_keeps_its_residuals_and_stays_open(
    env,  # noqa: F811
    monkeypatch,
):
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    later = date(2027, 1, 1)
    # No year file covers the month, as at a gauge Stillwell hasn't backfilled.
    monkeypatch.setattr(tide, "stillwell_residuals", lambda g, m: None)
    monkeypatch.setattr(tide, "stillwell_version", lambda *a: None)
    monkeypatch.setattr(tide, "stillwell_digest", lambda *a: None)
    with open_store(env.store) as con:
        tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=later)
        monkeypatch.setenv("GRID_WATER_LEVELS", "stillwell")
        for _ in range(2):
            tide.build(con, stations, lambda: gauges, None, levels, version="v1", today=later)
        months = "SELECT fetched FROM lake.tide_residual_months"
        assert con.execute(months).fetchall() == [(date(1900, 1, 1),)]
    [(_, _, _, h, _, _)] = corrected(env)
    assert h == pytest.approx(1.75 + 0.1, abs=1e-6)


def test_a_new_month_stillwell_has_no_file_for_stays_open(env, monkeypatch):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    later = date(2027, 1, 1)
    monkeypatch.setattr(tide, "stillwell_residuals", lambda g, m: None)
    monkeypatch.setattr(tide, "stillwell_version", lambda *a: None)
    monkeypatch.setattr(tide, "stillwell_digest", lambda *a: None)
    monkeypatch.setenv("GRID_WATER_LEVELS", "stillwell")
    with open_store(env.store) as con:
        for _ in range(3):
            tide.build(con, stations, lambda: gauges, None, levels, version="v1", today=later)
        months = "SELECT fetched FROM lake.tide_residual_months"
        assert con.execute(months).fetchall() == [(date(1900, 1, 1),)]


def test_a_final_stillwell_month_is_fetched_again_when_its_residuals_would_change(
    env,  # noqa: F811
    monkeypatch,
):
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    later = date(2027, 1, 1)
    files = {"version": "aaa", "residual": 0.1, "rows": True}

    def answer(gauge, month):
        if not files["rows"]:
            return []
        return [(t, files["residual"]) for t, _ in residuals(gauge, month)]

    monkeypatch.setattr(tide, "stillwell_residuals", answer)
    monkeypatch.setattr(tide, "stillwell_version", lambda g, m, version=None: files["version"])
    monkeypatch.setattr(
        tide, "stillwell_digest", lambda g, m: repr((files["residual"], files["rows"]))
    )
    monkeypatch.setenv("GRID_WATER_LEVELS", "stillwell")

    def run():
        tide.build(con, stations, lambda: gauges, None, levels, version="v1", today=later)
        [(h,)] = con.execute(
            """SELECT tide FROM corrected_points_in(
              (SELECT any_value(cell_id) FROM lake.points), [], 0, 10800)"""
        ).fetchall()
        return h

    with open_store(env.store) as con:
        assert run() == pytest.approx(1.75 + 0.1, abs=1e-6)
        kept = "SELECT version FROM lake.tide_residual_versions"
        # The year file rewritten, as the current year's is daily, but this month unchanged:
        # only its version is brought up to date.
        files["version"] = "bbb"
        cells.build(con)
        assert run() == pytest.approx(1.75 + 0.1, abs=1e-6)
        assert cells.changed(con) == []
        assert con.execute(kept).fetchall() == [("bbb",)]
        # Its file unchanged: not fetched again, whatever it would give.
        files["residual"] = 0.3
        assert run() == pytest.approx(1.75 + 0.1, abs=1e-6)
        # Its file changed, and with it the month.
        files["version"] = "ccc"
        assert run() == pytest.approx(1.75 + 0.3, abs=1e-6)
        # Written since by another build, as an older release would after a rollback.
        con.execute("UPDATE lake.tide_residual_months SET fetched = DATE '2026-12-31'")
        files["residual"] = 0.5
        assert run() == pytest.approx(1.75 + 0.5, abs=1e-6)
        # Stillwell's quality control takes back every value that month.
        files["version"], files["rows"] = "ddd", False
        assert run() == pytest.approx(1.75, abs=1e-6)


def test_stillwell_takes_the_nearest_gauge_slackwater_can_predict(env, monkeypatch):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    # A river gauge at the station, with no tide for Slackwater to predict, and g1 farther.
    river = {"id": "river", "lon": lon + 0.2, "lat": lat}
    g1 = {"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}
    later = date(2027, 1, 1)
    asked = []

    def from_stillwell(gauge, month):
        asked.append(gauge)
        return [(t, 0.2) for t, _ in residuals(gauge, month)]

    monkeypatch.setattr(tide, "stillwell_residuals", from_stillwell)
    monkeypatch.setattr(tide, "stillwell_version", lambda *a: "v")
    monkeypatch.setattr(tide, "stillwell_digest", lambda *a: "d")
    gauge = "SELECT gauge FROM lake.tide_stations WHERE station = 'far'"
    with open_store(env.store) as con:
        tide.build(con, stations, lambda: [river], residuals, levels, version="v1", today=later)
        assert con.execute(gauge).fetchall() == [("river",)]
        # Stillwell mode leaves it: its observed level is the river's stage, not weather.
        monkeypatch.setenv("GRID_WATER_LEVELS", "stillwell")
        tide.build(con, stations, lambda: [river], None, levels, version="v1", today=later)
        assert con.execute(gauge).fetchall() == [(None,)]
        assert asked == []
        [(h,)] = con.execute(
            """SELECT tide FROM corrected_points_in(
              (SELECT any_value(cell_id) FROM lake.points), [], 0, 10800)"""
        ).fetchall()
        assert h == pytest.approx(1.75, abs=1e-6)
        # The next gauge in reach that Slackwater can predict takes its place.
        tide.build(con, stations, lambda: [river, g1], None, levels, version="v1", today=later)
        assert con.execute(gauge).fetchall() == [("g1",)]
        assert set(asked) == {"g1"}
    [(_, _, _, h, _, _)] = corrected(env)
    assert h == pytest.approx(1.75 + 0.2, abs=1e-6)


def test_a_stillwell_error_keeps_the_month_as_it_was(tmp_path, monkeypatch):
    def broken(gauge, month):
        raise duckdb.HTTPException("HTTP 503")

    monkeypatch.setattr(tide, "stillwell_residuals", broken)
    monkeypatch.setattr(tide, "stillwell_version", lambda *a: "v")
    monkeypatch.setattr(tide, "stillwell_digest", lambda *a: "d")
    with open_store(LocalObjects(tmp_path / "s")) as con:
        con.execute("CREATE TEMP TABLE old_levels AS SELECT * FROM lake.tide_levels LIMIT 0")
        assert tide.fetch_residuals(con, [("g1", date(2026, 1, 1))], date(2026, 6, 1), broken) == []


def test_old_days_that_gain_levels_mark_their_tiles(env):  # noqa: F811
    # Soundings from months back, gridded raw, then given tide levels.
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        cells.build(con)
        tide.build(con, stations, list, residuals, levels, version="v1", today=date(2027, 1, 1))
        assert cells.changed(con) == [TILE]


@pytest.mark.skipif(
    not shutil.which("node") or not (tide.PREDICT.parent / "node_modules").exists(),
    reason="needs node and `npm ci` in slackwater/",
)
def test_levels_come_from_the_slackwater_engine():
    stations = {s["id"]: s for s in tide.slackwater_stations()}
    cbbt = stations["noaa/8638863"]
    assert cbbt["commercial_use"] and cbbt["accepted"] and cbbt["chart_datum"] == "MLLW"
    [series] = tide.slackwater_levels(
        [{"station": "noaa/8638863", "start": 1717200000, "end": 1717203600, "step": 1800}]
    )
    # 2024-06-01 00:00Z at Chesapeake Bay Bridge Tunnel. NOAA predicts 0.257 m MLLW.
    assert [t for t, _ in series] == [1717200000, 1717201800, 1717203600]
    assert series[0][1] == pytest.approx(0.2547, abs=1e-3)


@pytest.mark.skipif(
    not shutil.which("node") or not (tide.PREDICT.parent / "node_modules").exists(),
    reason="needs node and `npm ci` in slackwater/",
)
def test_redirected_station_predictions_use_the_catalog_datum():
    legacy = "ticon/minamidaito-ma82-jpn-jodc_jma"
    replacement = "jma/DJ"
    stations = {s["id"]: s for s in tide.slackwater_stations()}
    listed = stations[legacy] if legacy in stations else stations[replacement]
    request = {"station": legacy, "start": 1717200000, "end": 1717203600, "step": 1800}
    redirected, explicit = tide.slackwater_levels(
        [request, request | {"station": listed["id"], "datum": listed["chart_datum"]}]
    )

    assert len(redirected) == len(explicit) == 3
    assert [height for _, height in redirected] == pytest.approx(
        [height for _, height in explicit], abs=1e-6
    )
    assert listed["id"] == replacement
    assert listed["chart_datum"] == "CD"


@pytest.mark.skipif(
    not shutil.which("node") or not (tide.PREDICT.parent / "node_modules").exists(),
    reason="needs node and `npm ci` in slackwater/",
)
def test_a_station_the_database_lacks_leaves_its_days_empty_every_time():
    known = {"station": "noaa/8638863", "start": 1717200000, "end": 1717203600, "step": 1800}
    unknown = known | {"station": "nowhere/1"}
    missing, again, series = tide.slackwater_levels([unknown, unknown, known])
    assert missing == again == []
    assert len(series) == 3


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_database_that_wont_load_fails_the_run_rather_than_every_station(tmp_path, monkeypatch):
    # Empty series would mark the stations unpredictable, so their cells would move.
    modules = {
        "@slackwater/database": 'export const loadStations = () => Promise.reject(new Error("bad"));',
        "slackwater": 'export const findStation = () => Promise.reject(new Error("bad"));',
    }
    for name, source in modules.items():
        package = tmp_path / "node_modules" / name
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"type": "module", "main": "index.js"}')
        (package / "index.js").write_text(source)
    helper = tmp_path / "predict.mjs"
    shutil.copy(tide.PREDICT, helper)
    monkeypatch.setattr(tide, "PREDICT", helper)
    request = {"station": "noaa/8638863", "start": 1717200000, "end": 1717203600, "step": 1800}
    with pytest.raises(RuntimeError, match="Slackwater helper failed"):
        tide.slackwater_levels([request])


# Calibration


def test_steps_split_where_offsets_move_and_not_on_noise():
    rng = np.random.default_rng(1)
    flat = rng.normal(-1, 0.1, 30)
    assert calibrate.steps(flat) == []
    stepped = np.concatenate([rng.normal(-1, 0.1, 12), rng.normal(-2, 0.1, 9)])
    assert calibrate.steps(stepped) == [12]
    # Too few transits on one side to call it a step.
    assert calibrate.steps(np.concatenate([np.full(12, -1.0), np.full(3, -2.0)])) == []
    # A shift smaller than STEP_M isn't one, however clean.
    assert calibrate.steps(np.concatenate([np.full(10, -1.0), np.full(10, -1.2)])) == []


def reference(path, cols, res=4, elevation=-10.0, rows=(4990, 5010)):
    """A flat surveyed seabed 10 m deep (NAVD88, separation 0) over base columns `cols`
    of rows 4990-5010, in UTM metres as BlueTopo is."""
    w, s = at(rows[0], cols[0], 0, 0)
    e, n = at(rows[1], cols[1], 0, 0)
    crs = "EPSG:32618"
    left, bottom, right, top = transform_bounds("EPSG:4326", crs, w, s, e, n)
    width, height = round((right - left) / res), round((top - bottom) / res)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=width,
        height=height,
        count=2,
        dtype="float32",
        crs=crs,
        transform=from_bounds(left, bottom, right, top, width, height),
        nodata=np.nan,
    ) as dst:
        dst.write(
            np.stack([np.full((height, width), elevation), np.full((height, width), 0.5)]).astype(
                "float32"
            )
        )
        dst.update_tags(VERTICALDATUMWKT='VERTCRS["navd88",VDATUM["navd88"]]')
    return str(path)


def transit(n, vessel, depth, cols, slot, r=5000):
    """One file, in its own 20 minutes: a sounding per 2/3″ pixel along a row, wobbling
    5 cm so it's no stuck sounder."""
    rows = [
        (slot * 1200 + i * 10, *at(r, c), depth + (0.05 if i % 2 else -0.05))
        for i, c in enumerate(range(cols[0], cols[1], 2))
    ]
    return n, rows, vessel


def calibrated(env, transits, ref, monkeypatch):  # noqa: F811
    for n, rows, vessel in transits:
        put(env, n, rows, vessel)
    env.run("noaa")
    monkeypatch.setattr("grid.reference.coops_separation", lambda: lambda lon, lat: 0.0)
    with open_store(env.store) as con:
        untided(con)
        return calibrate.run(con, [ref])


def untided(con):
    """Run tide with its only station out of reach, so depths stay as logged."""
    lon, lat = at(5000, 0)
    remote = {
        "id": "remote",
        "lon": lon + 5,
        "lat": lat,
        "commercial_use": True,
        "accepted": True,
        "has_datums": True,
        "chart_datum": "MLLW",
    }
    tide.build(con, lambda: [remote], list, residuals, levels, version="v1")


def segments(env):  # noqa: F811
    return {
        (v, s): (round(o, 2), st)
        for v, s, o, st in env.query(
            "SELECT vessel, segment, offset_m, status FROM lake.calibration ORDER BY ALL"
        )
    }


FLEET = [
    # Over the surveyed seabed and on into open water: anchored at -0.5.
    *(transit(1 + i, "AQM-A", 9.5, (0, 240), i) for i in range(3)),
    # Only where the survey isn't, crossing A: -1.2 from six crossing transits.
    *(transit(10 + i, "AQM-B", 8.8, (130, 190), 10 + i) for i in range(6)),
    # A sounder moved after six transits: -1.0, then -2.0.
    *(transit(20 + i, "AQM-C", 9.0, (130, 190), 20 + i) for i in range(6)),
    *(transit(30 + i, "AQM-C", 8.0, (130, 190), 30 + i) for i in range(6)),
    # Two crossing transits aren't enough to call it calibrated.
    *(transit(40 + i, "AQM-D", 7.0, (130, 190), 40 + i) for i in range(2)),
]


# Each transit's medians a file at a time give the same steps and offsets as all at once.
@pytest.mark.parametrize("batch", [calibrate.TRANSIT_ROWS, 1])
def test_offsets_per_step_segment_from_anchors_and_crossings(env, tmp_path, monkeypatch, batch):  # noqa: F811
    monkeypatch.setattr(calibrate, "TRANSIT_ROWS", batch)
    ref = reference(tmp_path / "ref.tif", (0, 110))
    totals = calibrated(env, FLEET, ref, monkeypatch)
    assert totals["steps"] == 1
    # Within the 5 cm wobble, which a median of an even split lands on either side of.
    want = {
        ("AQM-A", 0): (-0.5, "anchored"),
        ("AQM-B", 0): (-1.2, "crossover"),
        ("AQM-C", 0): (-1.0, "crossover"),
        ("AQM-C", 1): (-2.0, "crossover"),
        ("AQM-D", 0): (-3.0, "uncalibrated"),
    }
    got = segments(env)
    assert got.keys() == want.keys()
    for key, (offset, status) in want.items():
        assert got[key][0] == pytest.approx(offset, abs=0.06) and got[key][1] == status
    # The step starts at C's first transit after it.
    [(start,)] = env.query(
        "SELECT t_start FROM lake.calibration WHERE vessel = 'AQM-C' AND segment = 1"
    )
    assert start == T0 + timedelta(seconds=30 * 1200)
    # Calibrated soundings read the surveyed 10 m, within their 5 cm wobble; D's read as logged.
    for u, _, raw, _, offset, depth in corrected(env):
        if u == "AQM-D":
            assert offset is None and depth == raw
        else:
            assert depth == pytest.approx(10.0, abs=0.11)
    assert env.query("SELECT DISTINCT tile_id, reason FROM lake.tile_changes") == [
        (TILE, "calibration")
    ]


def test_calibration_reads_a_dense_tile_in_bands_as_it_would_whole(env, monkeypatch):  # noqa: F811
    # Two vessels over rows 4990-5010: across a band edge (5004), with both rows of the
    # pixels beside an odd row (4995) sounded, so a band that split a pixel would show.
    for n, vessel in ((1, "AQM-A"), (2, "AQM-B")):
        cover = [(r, c) for r in range(4990, 5011) for c in range(n, 40, 3)]
        put(
            env,
            n,
            [(i * 2, *at(r, c), 9.0 + 0.1 * (i % 3)) for i, (r, c) in enumerate(cover)],
            vessel,
        )
    env.run("noaa")
    with open_store(env.store) as con:
        untided(con)
        calibrate.reduce(con)
        whole = sorted(con.execute("FROM cal_obs").fetchall())
        monkeypatch.setattr(calibrate, "REDUCE_POINTS", 1)
        [(partition,)] = con.execute("SELECT DISTINCT cell_id FROM lake.points").fetchall()
        assert len(cells.units(con, partition, [], rows=18, points=calibrate.REDUCE_POINTS)) > 1
        calibrate.reduce(con, full=True)
        banded = sorted(con.execute("FROM cal_obs").fetchall())
    assert len(whole) > 100 and banded == whole


def test_calibration_reduces_only_the_files_whose_inputs_moved(env, tmp_path, monkeypatch):  # noqa: F811
    # E's second file repeats most of its first, which dedupe gives the lower file_id.
    n, first, v = transit(56, "AQM-E", 9.0, (0, 60), 60)
    _, later, _ = transit(57, "AQM-E", 9.0, (60, 120), 61)
    second = (57, first[10:] + later, v)
    totals = calibrated(
        env, [*FLEET, (n, first, v), second], reference(tmp_path / "r.tif", (0, 110)), monkeypatch
    )
    assert totals["reduced_files"] == len(FLEET) + 2

    def reduced(con):
        """The files a reduce read, after checking it kept what a full one would."""
        _, files = calibrate.reduce(con)
        kept = sorted(con.execute("FROM lake.file_medians").fetchall())
        assert (
            calibrate.reduce(con, full=True)[1]
            == con.execute("SELECT count(*) FROM lake.files WHERE status = 'active'").fetchone()[0]
        )
        assert sorted(con.execute("FROM lake.file_medians").fetchall()) == kept
        assert sorted(con.execute("SELECT * EXCLUDE (lost) FROM cal_obs").fetchall()) == kept
        return files

    def file_of(key):
        return f"(SELECT file_id FROM lake.files WHERE key LIKE '%\\_{key}\\_pointData.csv' ESCAPE '\\')"

    with open_store(env.store) as con:
        # Nothing changed, nothing read.
        assert calibrate.reduce(con) == (0, 0)
        # A new transit is read alone: a higher file_id changes no other file's soundings.
        n, rows, v = transit(50, "AQM-B", 8.79, (130, 190), 50)
        put(env, n, rows, v)
    env.run("noaa")
    with open_store(env.store) as con:
        assert reduced(con) == 1
    # One in cells no earlier file reached moves no other file once tide takes them in.
    n, rows, v = transit(51, "AQM-B", 8.79, (130, 190), 51, r=5000 + 270)
    put(env, n, rows, v)
    env.run("noaa")
    with open_store(env.store) as con:
        untided(con)
        assert con.execute("SELECT count(DISTINCT tile_id) FROM lake.tide_cells").fetchall() == [
            (1,)
        ]
        assert reduced(con) == 1
        # A track flag on one sounding moves its file alone.
        con.execute(
            f"""INSERT INTO lake.qc_flags SELECT {catalog.POINT_ID}, 'reject', 'jump',
              {calibrate.QC_VERSION}, p.cell_id, p.tile_id
            FROM lake.points p WHERE file_id = {file_of(1)} AND "row" = 3"""
        )
        assert reduced(con) == 1
        # Without E's first file, its second keeps the soundings they share.
        con.execute(f"UPDATE lake.files SET status = 'superseded' WHERE file_id = {file_of(56)}")
        [(before,)] = con.execute(
            f"SELECT count(*) FROM lake.file_medians WHERE file_id = {file_of(57)}"
        ).fetchall()
        assert reduced(con) == 1
        [(after,)] = con.execute(
            f"SELECT count(*) FROM lake.file_medians WHERE file_id = {file_of(57)}"
        ).fetchall()
        assert after > before
        assert not con.execute(
            f"SELECT 1 FROM lake.file_tide_cells WHERE file_id = {file_of(56)}"
        ).fetchall()
        # A tide cell that takes a station moves every file of its tile.
        con.execute("UPDATE lake.tide_cells SET station_id = 1")
        con.execute(
            """INSERT INTO lake.tide_levels
            SELECT 1, unnest(generate_series(time_bucket(INTERVAL 30 MINUTE, min(time_min)),
              max(time_max), INTERVAL 30 MINUTE)), 0.2, 0, 0.05, 'test'
            FROM lake.files"""
        )
        assert reduced(con) == len(FLEET) + 3
        [(medians,)] = con.execute("SELECT count(*) FROM lake.file_medians").fetchall()
        assert medians > 0
        # A station's levels move the files that cover their day, and only those.
        con.execute(
            "INSERT INTO lake.tide_levels VALUES (1, '2000-01-01 12:00', 0.3, 0, 0.05, 'x')"
        )
        assert reduced(con) == 0
        [(day, covering)] = con.execute(
            """SELECT d, count(*) FILTER (WHERE time_min::DATE <= d AND time_max::DATE >= d)
            FROM lake.files, (SELECT max(time_max)::DATE AS d FROM lake.files)
            WHERE status = 'active' GROUP BY 1"""
        ).fetchall()
        con.execute("UPDATE lake.tide_levels SET level = 0.3 WHERE slot::DATE = $day", {"day": day})
        assert 0 < reduced(con) == covering
        # An Open Waters file over E's NOAA file takes its soundings (rule 5), points or not.
        assert con.execute(
            f"SELECT 1 FROM lake.file_medians WHERE file_id = {file_of(57)}"
        ).fetchall()
        con.execute(
            f"""INSERT INTO lake.files (file_id, source, vessel, content_hash, time_min,
              time_max, point_count, has_points, status)
            SELECT (SELECT max(file_id) + 1 FROM lake.files), 'openwaters', 'AQM-E', 'ow',
              time_min, time_max, 0, false, 'active'
            FROM lake.files WHERE file_id = {file_of(57)}"""
        )
        assert reduced(con) == 2
        assert not con.execute(
            f"SELECT 1 FROM lake.file_medians WHERE file_id = {file_of(57)}"
        ).fetchall()
        # And new code moves every file.
        monkeypatch.setattr(calibrate, "CODE", "new")
        assert calibrate.reduce(con)[1] == len(FLEET) + 4


def test_a_noisy_tracks_soundings_dont_calibrate_its_vessel(env, tmp_path, monkeypatch):  # noqa: F811
    # A sounder hunting between 6 and 13 m over the surveyed 10 m: its 13 m side is noise
    # and its 6 m side unconfirmed shoals, so nothing it logged reaches calibration.
    ref = reference(tmp_path / "ref.tif", (0, 110))
    hunting = []
    for n, rows, vessel in (transit(1 + i, "AQM-H", 10.0, (0, 240), i) for i in range(3)):
        rows = [(s, lon, lat, 6.0 if j % 2 else 13.0) for j, (s, lon, lat, _) in enumerate(rows)]
        hunting.append((n, rows, vessel))
    calibrated(env, hunting, ref, monkeypatch)
    assert [status for (v, _), (_, status) in segments(env).items() if v == "AQM-H"] in (
        [],
        ["uncalibrated"],
    )


def test_offsets_republish_only_past_their_standard_error(env, tmp_path, monkeypatch):  # noqa: F811
    ref = reference(tmp_path / "ref.tif", (0, 110))
    calibrated(env, FLEET, ref, monkeypatch)
    with open_store(env.store) as con:
        cells.done(con, [TILE])
        before = segments(env)
        # The same soundings again: nothing moves, nothing goes stale.
        assert calibrate.run(con)["dirty_tiles"] == 0
    assert segments(env) == before
    # One more transit of B a centimetre off: inside its standard error, so kept.
    n, rows, v = transit(50, "AQM-B", 8.79, (130, 190), 50)
    put(env, n, rows, v)
    env.run("noaa")
    [(old,)] = env.query("SELECT offset_m FROM lake.calibration WHERE vessel = 'AQM-B'")
    with open_store(env.store) as con:
        calibrate.run(con)
    [(new,)] = env.query("SELECT offset_m FROM lake.calibration WHERE vessel = 'AQM-B'")
    assert new == old
    # The new file takes its segment's offset, so only its tile is stale.
    assert env.query("SELECT DISTINCT tile_id FROM lake.tile_changes") == [(TILE,)]


def test_an_offset_that_moves_past_its_standard_error_republishes(env, tmp_path, monkeypatch):  # noqa: F811
    ref = reference(tmp_path / "ref.tif", (0, 110))
    calibrated(env, FLEET, ref, monkeypatch)
    with open_store(env.store) as con:
        cells.done(con, [TILE])
    # Twelve more transits of B a quarter metre shallower, too little to be a step, pull
    # its offset well past its standard error.
    for i in range(12):
        put(env, *transit(42 + i, "AQM-B", 8.55, (130, 190), 50 + i)[:2], "AQM-B")
    env.run("noaa")
    [(old,)] = env.query("SELECT offset_m FROM lake.calibration WHERE vessel = 'AQM-B'")
    with open_store(env.store) as con:
        calibrate.run(con)
    [(new, se)] = env.query("SELECT offset_m, se_m FROM lake.calibration WHERE vessel = 'AQM-B'")
    assert abs(new - old) > se
    assert env.query("SELECT DISTINCT tile_id FROM lake.tile_changes") == [(TILE,)]


def test_cells_use_corrected_depths_and_count_corrections(env, tmp_path, monkeypatch):  # noqa: F811
    ref = reference(tmp_path / "ref.tif", (0, 110))
    calibrated(env, FLEET, ref, monkeypatch)
    with open_store(env.store) as con:
        assert cells.changed(con) == [TILE]
        cells.build(con, cells.changed(con))
        cells.done(con, [TILE])
        assert cells.changed(con) == []
    rows = env.query(
        """SELECT median, count, tided, calibrated FROM lake.cells
        WHERE col * level * 1 >= 130"""
    )
    assert rows
    for median, count, tided, calibrated_ in rows:
        # D's uncalibrated 7 m soundings are shoals nothing confirms, out of the cells.
        assert tided == 0 and calibrated_ == count
        assert median == pytest.approx(10.0, abs=0.11)


def test_a_store_with_nothing_to_calibrate_publishes_nothing(env):  # noqa: F811
    with open_store(env.store) as con:
        untided(con)
        assert calibrate.run(con)["segments"] == 0
    assert env.query("SELECT count(*) FROM lake.calibration") == [(0,)]


def test_offsets_past_the_plausible_range_are_never_applied(env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(calibrate, "OFFSET_RANGE_M", (-1.1, 3.0))
    ref = reference(tmp_path / "ref.tif", (0, 110))
    calibrated(env, FLEET, ref, monkeypatch)
    got = segments(env)
    assert got[("AQM-A", 0)][1] == "anchored"
    assert got[("AQM-B", 0)][1] == got[("AQM-C", 1)][1] == "rejected"
    applied = {u for u, *_, offset, _ in corrected(env) if offset is not None}
    assert applied == {"AQM-A", "AQM-C"}


def test_a_source_added_later_samples_the_pixels_others_missed(env, tmp_path, monkeypatch):  # noqa: F811
    calibrated(env, FLEET, reference(tmp_path / "left.tif", (0, 110)), monkeypatch)
    assert segments(env)[("AQM-B", 0)][1] == "crossover"
    (tmp_path / "right").mkdir()
    right = reference(tmp_path / "right" / "right.tif", (130, 190))
    with open_store(env.store) as con:
        calibrate.run(con, [right])
    # The later source is sampled at the pixels the first didn't cover.
    covered = env.query(
        f"""SELECT count(*) FROM lake.reference_pixels
        WHERE source = '{right}' AND depth IS NOT NULL"""
    )
    assert covered == [(30,)]


def test_the_overlay_credits_the_stations_and_surveys_it_used(env, tmp_path, monkeypatch):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        assert overlay.attribution(con) == (
            "Crowd Depth, NOAA DCDB crowdsourced bathymetry; deep water from "
            "GEBCO Compilation Group (2026) GEBCO 2026 Grid"
        )
        tide.build(con, stations, list, residuals, levels, version="v1")
        credit = overlay.attribution(con)
    assert "Slackwater" in credit and "Far station, CC BY 4.0" in credit


def test_the_first_tide_run_on_a_built_grid_settles_after_its_tiles(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        cells.build(con)
        tide.build(con, stations, list, residuals, levels, version="v1", today=date(2027, 1, 1))
        assert cells.settled(con) and cells.changed(con) == [TILE]
        cells.build(con, cells.changed(con))
        cells.done(con, [TILE])
        assert env_marker(con) == cells.inputs(con)


def env_marker(con):
    [(value,)] = con.execute("SELECT value FROM lake.store_meta WHERE key = 'cells'").fetchall()
    return value


def test_a_station_that_leaves_hands_its_cells_to_the_next(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    later = date(2027, 1, 1)
    near = {
        "id": "near",
        "lon": lon + 0.1,
        "lat": lat,
        "commercial_use": True,
        "accepted": True,
        "has_datums": True,
        "chart_datum": "MLLW",
    }
    with open_store(env.store) as con:
        tide.build(
            con, lambda: [*stations(), near], list, residuals, levels, version="v1", today=later
        )
        cells.build(con)
        # The next release drops "near": its cells go to "far", and their tiles are stale.
        tide.build(con, stations, list, residuals, levels, version="v1", today=later)
        assert cells.changed(con) == [TILE]
        [(station,)] = con.execute(
            """SELECT s.station FROM lake.tide_cells JOIN lake.tide_stations s USING (station_id)"""
        ).fetchall()
        assert station == "far"
        assert con.execute(
            "SELECT count(*) FROM lake.tide_stations WHERE station = 'near'"
        ).fetchone() == (0,)


def test_cells_an_older_build_wrote_are_never_settled(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        cells.build(con)
        assert cells.settled(con)
        con.execute("UPDATE lake.cells SET grid_version = grid_version - 1")
        assert not cells.settled(con)


def test_gauges_without_residuals_and_faulty_readings(monkeypatch):
    replies = {
        "water_level": {
            "data": [{"t": "2026-01-01 00:00", "v": "1.0"}, {"t": "2026-01-01 00:06", "v": "9.0"}]
        },
        "predictions": {
            "predictions": [
                {"t": "2026-01-01 00:00", "v": "0.8"},
                {"t": "2026-01-01 00:06", "v": "0.8"},
            ]
        },
    }
    monkeypatch.setattr(tide, "_get", lambda url, params: replies[params["product"]])
    # An 8.2 m residual is a faulty reading, not weather.
    assert tide.coops_residuals("g", date(2026, 1, 1)) == [
        (datetime(2026, 1, 1), pytest.approx(0.2))
    ]
    # A Great Lakes gauge has neither MLLW nor predictions: no residual, not a failure.
    replies["water_level"] = {"error": {"message": "There is no MLLW for the station: 9063020"}}
    replies["predictions"] = {
        "error": {"message": "Great Lakes stations don't have Predictions data."}
    }
    assert tide.coops_residuals("9063020", date(2026, 1, 1)) == []
    replies["water_level"] = {"error": {"message": "Service unavailable"}}
    with pytest.raises(RuntimeError):
        tide.coops_residuals("g", date(2026, 1, 1))


def test_a_point_on_a_tiles_edge_is_in_a_tide_cell_of_its_tile(env):  # noqa: F811
    lon, lat = at(0, 0)
    put(env, 1, [(0, lon, LAT0 + 1 - 1e-15, 5.0), (10, LON0 + 1 - 1e-15, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1", today=date(2027, 1, 1))
    cells_ = env.query("SELECT tide_cell, tile_id FROM lake.tide_cells")
    assert len(cells_) == 2 and len({c for c, _ in cells_}) == 2
    for cell, tile in cells_:
        assert (cell // 18000 // 50, cell % 18000 // 50) == (tile // 360, tile % 360)


def test_a_store_built_before_correction_columns_gains_them(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        con.execute("ALTER TABLE lake.cells DROP COLUMN tided")
        con.execute("ALTER TABLE lake.cells DROP COLUMN calibrated")
    with open_store(env.store) as con:
        cells.build(con)
    assert env.query("SELECT count(tided), count(calibrated) FROM lake.cells")[0][0] > 0


def test_most_stations_leaving_at_once_is_refused(env, monkeypatch):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    monkeypatch.setattr(tide, "GUARDED_STATIONS", 1)
    near = {
        "id": "near",
        "lon": lon + 0.05,
        "lat": lat,
        "commercial_use": True,
        "accepted": True,
        "has_datums": True,
        "chart_datum": "MLLW",
    }
    with open_store(env.store) as con:
        tide.build(con, lambda: [*stations(), near], list, residuals, levels, version="v1")
        with pytest.raises(RuntimeError, match="would leave at once"):
            tide.build(con, stations, list, residuals, levels, version="v1")


def test_a_new_engine_version_predicts_every_level_again(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    later = date(2027, 1, 1)
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1", today=later)
        cells.build(con)

        def revised(requests):
            return [[[t, h + 0.1] for t, h in s] for s in levels(requests)]

        assert tide.build(con, stations, list, residuals, revised, version="v2", today=later) == 1
        assert cells.changed(con) == [TILE]
    [(_, _, _, h, _, _)] = corrected(env)
    assert h == pytest.approx(1.85, abs=1e-6)


def test_a_station_that_joins_nearer_takes_the_cells_over(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    later = date(2027, 1, 1)
    near = {
        "id": "near",
        "lon": lon + 0.05,
        "lat": lat,
        "commercial_use": True,
        "accepted": True,
        "has_datums": True,
        "chart_datum": "MLLW",
    }
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1", today=later)
        cells.build(con)
        tide.build(
            con, lambda: [*stations(), near], list, residuals, levels, version="v1", today=later
        )
        assert cells.changed(con) == [TILE]
    [(station,)] = env.query(
        "SELECT s.station FROM lake.tide_cells JOIN lake.tide_stations s USING (station_id)"
    )
    assert station == "near"


def test_a_day_the_engine_cant_predict_is_never_marked(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")

    def blank(requests):
        return [[[t, None] for t, _ in s] for s in levels(requests)]

    with open_store(env.store) as con:
        cells.build(con)
        tide.build(con, stations, list, residuals, blank, version="v1", today=date(2027, 1, 1))
        assert con.execute("SELECT count(*) FROM lake.tide_levels").fetchone() == (0,)
        assert cells.changed(con) == []


def test_offsets_solved_before_tide_block_the_overlay(env, tmp_path, monkeypatch):  # noqa: F811
    ref = reference(tmp_path / "ref.tif", (0, 110))
    calibrated(env, FLEET, ref, monkeypatch)
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1", today=date(2027, 1, 1))
        cells.build(con)
        with pytest.raises(RuntimeError, match="since calibration"):
            overlay.build(con, tmp_path / "out")
        calibrate.run(con)
        cells.build(con)
        assert con.execute(
            "SELECT value FROM lake.store_meta WHERE key = 'calibration_tide'"
        ).fetchone() == (cells.tides(con),)


def test_soundings_awaiting_their_tide_stay_out_of_calibration(env, tmp_path, monkeypatch):  # noqa: F811
    for n, rows, vessel in FLEET:
        put(env, n, rows, vessel)
    env.run("noaa")

    def blank(requests):
        return [[[t, None] for t, _ in s] for s in levels(requests)]

    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, blank, version="v1", today=date(2027, 1, 1))
        assert calibrate.run(con)["segments"] == 0


def test_the_finest_raster_of_a_source_wins(env, tmp_path, monkeypatch):  # noqa: F811
    refs = tmp_path / "refs"
    refs.mkdir()
    # Named to sort first: a coarse tile around the fine one, a metre off.
    reference(refs / "a_coarse.tif", (0, 110), res=16, elevation=-11.0)
    reference(refs / "b_fine.tif", (0, 110))
    calibrated(env, FLEET, str(refs), monkeypatch)
    assert segments(env)[("AQM-A", 0)][0] == pytest.approx(-0.5, abs=0.06)


def test_a_catalog_tile_with_no_link_yet_is_tried_again(tmp_path):
    path = tmp_path / "scheme.gpkg"
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE t (fid INTEGER PRIMARY KEY, link TEXT, sha TEXT)")
        db.execute('CREATE VIRTUAL TABLE "rtree_t_geom" USING rtree(id, minx, maxx, miny, maxy)')
        db.executemany("INSERT INTO t VALUES (?, ?, NULL)", [(1, "https://x/a.tif"), (2, None)])
        db.executemany('INSERT INTO "rtree_t_geom" VALUES (?, 0, 1, 0, 1)', [(1,), (2,)])
        db.commit()
    catalogs = {"bluetopo": (path, "t", "link", "sha", False)}
    paths, pending = reference_mod.rasters("bluetopo", (0, 0, 1, 1), catalogs)
    assert paths == ["/vsicurl/https://x/a.tif"] and pending == [[0, 0, 1, 1]]


def test_a_segment_reading_too_deep_to_correct_is_left_out(env, tmp_path, monkeypatch):  # noqa: F811
    # A reads 4 m deep: past any plausible offset, and in the unsafe direction.
    deep = [transit(1 + i, "AQM-A", 14.0, (0, 240), i) for i in range(3)]
    calibrated(env, [*deep, *FLEET[3:]], reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    assert segments(env)[("AQM-A", 0)][1] == "rejected"
    excluded = {u for u, *_, x in corrected(env, "excluded") if x}
    assert excluded == {"AQM-A"}
    with open_store(env.store) as con:
        cells.build(con)
    assert env.query("SELECT count(*) FROM lake.cells WHERE col < 55") == [(0,)]


def test_a_late_file_takes_its_segments_offset(env, tmp_path, monkeypatch):  # noqa: F811
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    put(env, *transit(50, "AQM-B", 8.8, (130, 190), 50)[:2], "AQM-B")
    env.run("noaa")
    with open_store(env.store) as con:
        calibrate.assign(con)
    got = {u: o for u, *_, o, _ in corrected(env) if u == "AQM-B"}
    assert got["AQM-B"] == pytest.approx(-1.2, abs=0.06)
    assert all(o is not None for u, *_, o, _ in corrected(env) if u == "AQM-B")


def test_a_run_that_would_drop_most_offsets_is_refused(env, tmp_path, monkeypatch):  # noqa: F811
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    monkeypatch.setattr(calibrate, "GUARDED_SEGMENTS", 1)
    with open_store(env.store) as con:
        # The reference gone: nothing anchors, so nothing would be calibrated.
        con.execute("DELETE FROM lake.reference_pixels")
        with pytest.raises(RuntimeError, match="down from"):
            calibrate.run(con)


def test_soundings_tide_hasnt_seen_stay_out_of_calibration(env, tmp_path, monkeypatch):  # noqa: F811
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    # A new vessel 5 km north, in cells `grid tide` hasn't assigned yet.
    for i in range(6):
        put(env, *transit(42 + i, "AQM-E", 8.0, (130, 190), 50 + i, r=5000 + 270)[:2], "AQM-E")
    env.run("noaa")
    with open_store(env.store) as con:
        calibrate.run(con)
    assert "AQM-E" not in {v for v, _ in segments(env)}


def test_a_gauges_weather_holds_through_the_months_last_half_hour(env):  # noqa: F811
    lon, lat = at(5000, 0)
    last = (datetime(2026, 9, 30, 23, 45) - T0).total_seconds()
    put(env, 1, [(last, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    with open_store(env.store) as con:
        tide.build(
            con, stations, lambda: gauges, residuals, levels, version="v1", today=date(2027, 1, 1)
        )
    [(*_, h, _, _)] = corrected(env)
    assert h == pytest.approx(1 + (23.75 / 24) + 0.1, abs=1e-6)


def test_a_gauge_that_cant_be_reached_falls_back_to_predictions_and_retries(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    later = date(2027, 1, 1)

    def refused(gauge, month):
        raise OSError("HTTP Error 403: Forbidden")

    with open_store(env.store) as con:
        tide.build(con, stations, lambda: gauges, refused, levels, version="v1", today=later)
        assert con.execute("SELECT DISTINCT method FROM lake.tide_levels").fetchall() == [
            ("predicted",)
        ]
        # Reachable again: the month is fetched and its days levelled with the weather.
        tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=later)
        assert con.execute("SELECT DISTINCT method FROM lake.tide_levels").fetchall() == [
            ("observed",)
        ]


def test_a_step_too_few_transits_show_leaves_them_alone(env, tmp_path, monkeypatch):  # noqa: F811
    # The Chesapeake's articulated tug-barge: two transits reading 0.3 m deep, then its
    # sounder moved, and ten reading 4.6 m shallow. Two transits can't make a step, so
    # the segment's offset is the ten's; the two early ones mustn't take it.
    ref = reference(tmp_path / "ref.tif", (0, 240), rows=(4990, 5110))
    tug = [
        *(transit(1 + i, "AQM-T", 10.3, (0, 110), i, r=5100) for i in range(2)),
        *(transit(10 + i, "AQM-T", 5.4, (0, 240), 10 + i) for i in range(10)),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, tug, ref, monkeypatch)
    [(offset, status)] = env.query(
        "SELECT offset_m, status FROM lake.calibration WHERE vessel = 'AQM-T'"
    )
    assert status == "anchored" and offset == pytest.approx(-4.6, abs=0.1)
    early = {f for (f,) in env.query("SELECT file_id FROM lake.calibration_outliers")}
    assert len(early) == 2
    for u, _, raw, _, ofs, depth in corrected(env):
        if u == "AQM-T" and raw > 10:
            assert ofs is None and depth == raw  # read as logged, uncalibrated
    with open_store(env.store) as con:
        cells.build(con)
    # No cell over the early transits is drawn deeper than they read.
    deepest = env.query(
        """SELECT max(depth) FROM lake.cells
        WHERE "row" * level <= 5100 AND ("row" + 1) * level > 5100"""
    )[0][0]
    assert deepest is not None and deepest <= 10.35 + 1e-4


def test_a_transit_that_lost_the_bottom_publishes_shoals(env, tmp_path, monkeypatch):  # noqa: F811
    # ROSEP-607cc5a5 at the Chesapeake's mouth: calibrated, then two transits reading a stuck
    # 0.8 m over 10 m of seabed, where its segment reads 5.4 m: lost bottom, not a draft.
    ref = reference(tmp_path / "ref.tif", (0, 240))
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        *(transit(20 + i, "AQM-T", 0.8, (0, 240), 20 + i) for i in range(2)),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, ref, monkeypatch)
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(2,)]
    got = {raw: c for u, _, raw, c in corrected(env, "depth_raw, lost_bottom") if u == "AQM-T"}
    assert {round(raw) for raw, c in got.items() if c} == {1}
    assert not any(c for raw, c in got.items() if raw > 5)
    with open_store(env.store) as con:
        cells.build(con)
    # The cells are drawn from the other transits, 10 m deep, never from the lost ones...
    assert env.query("SELECT min(depth) FROM lake.cells")[0][0] > 9
    # ...which still publish, as unconfirmed shoals.
    assert env.query("SELECT count(*), max(depth) FROM lake.shoals")[0] == (
        pytest.approx(len(fleet[10][1]) * 2, rel=0.1),
        pytest.approx(0.85, abs=0.01),
    )


def losing(n, vessel, depth, slot, share, r):
    """A transit along row `r` whose first `share` of soundings lost the bottom, wandering
    0.6 to 1.4 m, and whose others read `depth`."""
    n, rows, vessel = transit(n, vessel, depth, (0, 240), slot, r=r)
    k = round(len(rows) * share)
    return (
        n,
        [(ts, x, y, 0.6 + 0.1 * (i % 9) if i < k else d) for i, (ts, x, y, d) in enumerate(rows)],
        vessel,
    )


def gulf(env, tmp_path, monkeypatch):  # noqa: F811
    """ROSEP-607cc5a5 in the Gulf: it reads 2.3 m shallow where it holds the bottom, but loses
    it for up to most of a transit, over 8 and 12 m of surveyed seabed. Ingests the fleet and
    returns the references."""
    refs = [
        reference(tmp_path / "8.tif", (0, 240), elevation=-8.0, rows=(4990, 5010)),
        reference(tmp_path / "12.tif", (0, 240), elevation=-12.0, rows=(5090, 5110)),
    ]
    shares = [0.6, 0, 0.45, 0.8, 0.1, 0.55, 0.3, 0.7, 0.2, 0.4]
    fleet = [
        *(losing(1 + i, "AQM-T", 5.7, i, s, 5000) for i, s in enumerate(shares)),
        *(losing(20 + i, "AQM-T", 9.7, 20 + i, s, 5100) for i, s in enumerate(shares)),
        *(transit(40 + i, "AQM-A", 7.5, (0, 240), 40 + i) for i in range(3)),
        *(transit(50 + i, "AQM-A", 11.5, (0, 240), 50 + i, r=5100) for i in range(3)),
    ]
    for n, rows, vessel in fleet:
        put(env, n, rows, vessel)
    env.run("noaa")
    monkeypatch.setattr("grid.reference.coops_separation", lambda: lambda lon, lat: 0.0)
    with open_store(env.store) as con:
        untided(con)
    return refs


def test_lost_readings_dont_calibrate_a_vessel_shallow(env, tmp_path, monkeypatch):  # noqa: F811
    # Lost readings in its medians would calibrate it too shallow, and its true soundings
    # would correct too deep.
    refs = gulf(env, tmp_path, monkeypatch)
    with open_store(env.store) as con:
        calibrate.run(con, refs)
    got = segments(env)
    assert got[("AQM-A", 0)] == (pytest.approx(-0.5, abs=0.06), "anchored")
    assert got[("AQM-T", 0)] == (pytest.approx(-2.3, abs=0.06), "anchored")


def test_a_store_calibrated_with_lost_readings_corrects_without_reducing_again(
    env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    # A median's lost flag is judged each run from the kept medians, so a store calibrated
    # before lost readings were left out needs no file reduced again to correct its offsets.
    refs = gulf(env, tmp_path, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(calibrate, "LOST_PASSES", 0)
        with open_store(env.store) as con:
            calibrate.run(con, refs)
    assert segments(env)[("AQM-T", 0)][0] < -3
    with open_store(env.store) as con:
        totals = calibrate.run(con, refs)
    assert totals["reduced_files"] == 0
    assert segments(env)[("AQM-T", 0)] == (pytest.approx(-2.3, abs=0.06), "anchored")


def test_a_transit_lost_where_only_the_crowd_sounded_still_shows_it(env, tmp_path, monkeypatch):  # noqa: F811
    # T's two transits past the survey read 0.8 m where three other vessels read 10 m. T has
    # no other reading at those pixels, so nothing of its own is left there once they're
    # judged lost, and they're still measured against the other vessels.
    ref = reference(tmp_path / "ref.tif", (0, 110))
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 110), i) for i in range(10)),
        *(transit(20 + i, "AQM-T", 0.8, (130, 190), 20 + i) for i in range(2)),
        *(
            transit(30 + 3 * v + i, f"AQM-{v}", 9.5, (0, 240), 30 + 3 * v + i)
            for v in range(3)
            for i in range(3)
        ),
    ]
    calibrated(env, fleet, ref, monkeypatch)
    assert (
        env.query("SELECT round(transit_m), round(segment_m) FROM lake.calibration_outliers")
        == [(-9.0, -5.0)] * 2
    )
    assert {round(raw) for _, _, raw, c in corrected(env, "depth_raw, lost_bottom") if c} == {1}


@pytest.mark.parametrize(
    "first, second, want",
    [
        ((14, 9.5), (8, 4.0), [-0.5, -6.0]),  # the sounder's new reading in the minority
        ((5, 3.0), (20, 8.0), [-7.0, -2.0]),  # its old one
    ],
)
def test_a_sounders_real_move_stays_a_step(env, tmp_path, monkeypatch, first, second, want):  # noqa: F811
    # Against one offset per vessel the far side of the move reads lost, by every test of a
    # lost bottom. Its transits still show as a step, and each side reads the survey's 10 m.
    fleet = [
        *(transit(1 + i, "AQM-T", first[1], (0, 240), i) for i in range(first[0])),
        *(transit(30 + i, "AQM-T", second[1], (0, 240), 30 + i) for i in range(second[0])),
        *(transit(60 + i, "AQM-A", 9.5, (0, 240), 60 + i) for i in range(3)),
    ]
    totals = calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    got = segments(env)
    assert totals["steps"] == 1 and totals["stray_transits"] == 0
    assert [got[("AQM-T", s)][0] for s in (0, 1)] == pytest.approx(want, abs=0.06)
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(0,)]


def two_depths(tmp_path):
    return [
        reference(tmp_path / "7.tif", (0, 240), elevation=-7.0, rows=(4990, 5010)),
        reference(tmp_path / "13.tif", (0, 240), elevation=-13.0, rows=(5090, 5110)),
    ]


def run_over(env, refs, fleet, monkeypatch):  # noqa: F811
    for n, rows, vessel in fleet:
        put(env, n, rows, vessel)
    env.run("noaa")
    monkeypatch.setattr("grid.reference.coops_separation", lambda: lambda lon, lat: 0.0)
    with open_store(env.store) as con:
        untided(con)
        return calibrate.run(con, refs)


def test_a_stretch_that_doesnt_follow_the_seabed_isnt_a_step(env, tmp_path, monkeypatch):  # noqa: F811
    # T reads 3 m shallow, then for a run of transits holds 0.8 m over both 7 and 13 m of
    # survey. Its offset against each is as steady as a moved sounder's would be there.
    fleet = [
        *(
            transit(1 + i, "AQM-T", 4.0 + 6 * (i % 2), (0, 240), i, r=5000 + 100 * (i % 2))
            for i in range(12)
        ),
        *(
            transit(20 + i, "AQM-T", 0.8, (0, 240), 20 + i, r=5000 + 100 * (i % 2))
            for i in range(8)
        ),
        *(
            transit(40 + i, "AQM-A", 6.5 + 6 * (i % 2), (0, 240), 40 + i, r=5000 + 100 * (i % 2))
            for i in range(6)
        ),
    ]
    totals = run_over(env, two_depths(tmp_path), fleet, monkeypatch)
    assert totals["steps"] == 0
    assert segments(env)[("AQM-T", 0)] == (pytest.approx(-3.0, abs=0.06), "anchored")
    assert env.query("SELECT count(*) FROM lake.calibration_outliers") == [(8,)]


def test_a_move_that_follows_the_seabed_is_a_step_where_a_lost_one_isnt(env, tmp_path, monkeypatch):  # noqa: F811
    # The same run of transits, now reading 5 m shallower than before over either depth.
    fleet = [
        *(
            transit(1 + i, "AQM-T", 6.0 + 6 * (i % 2), (0, 240), i, r=5000 + 100 * (i % 2))
            for i in range(12)
        ),
        *(
            transit(20 + i, "AQM-T", 1.0 + 6 * (i % 2), (0, 240), 20 + i, r=5000 + 100 * (i % 2))
            for i in range(8)
        ),
        *(
            transit(40 + i, "AQM-A", 6.5 + 6 * (i % 2), (0, 240), 40 + i, r=5000 + 100 * (i % 2))
            for i in range(6)
        ),
    ]
    totals = run_over(env, two_depths(tmp_path), fleet, monkeypatch)
    got = segments(env)
    assert totals["steps"] == 1 and totals["stray_transits"] == 0
    assert [got[("AQM-T", s)][0] for s in (0, 1)] == pytest.approx([-1.0, -6.0], abs=0.06)


def test_a_first_stretch_that_doesnt_follow_the_seabed_joins_the_next(env, tmp_path, monkeypatch):  # noqa: F811
    fleet = [
        *(transit(1 + i, "AQM-T", 0.8, (0, 240), i, r=5000 + 100 * (i % 2)) for i in range(8)),
        *(
            transit(20 + i, "AQM-T", 4.0 + 6 * (i % 2), (0, 240), 20 + i, r=5000 + 100 * (i % 2))
            for i in range(12)
        ),
        *(
            transit(40 + i, "AQM-A", 6.5 + 6 * (i % 2), (0, 240), 40 + i, r=5000 + 100 * (i % 2))
            for i in range(6)
        ),
    ]
    assert run_over(env, two_depths(tmp_path), fleet, monkeypatch)["steps"] == 0
    assert segments(env)[("AQM-T", 0)] == (pytest.approx(-3.0, abs=0.06), "anchored")


def test_a_passage_over_deep_water_doesnt_cost_a_real_move_its_step(env, tmp_path, monkeypatch):  # noqa: F811
    # After a move T crosses 60 m of survey, too deep to anchor, once, where it reads 1 m: over
    # all the survey its segment wouldn't follow the seabed, though it plainly moved.
    refs = [
        *two_depths(tmp_path)[:1],
        reference(tmp_path / "60.tif", (0, 240), elevation=-60.0, rows=(5090, 5110)),
    ]
    fleet = [
        *(transit(1 + i, "AQM-T", 6.0, (0, 240), i) for i in range(12)),
        *(transit(20 + i, "AQM-T", 1.0, (0, 240), 20 + i) for i in range(8)),
        transit(30, "AQM-T", 1.0, (0, 240), 30, r=5100),
        *(transit(40 + i, "AQM-A", 6.5, (0, 240), 40 + i) for i in range(3)),
    ]
    assert run_over(env, refs, fleet, monkeypatch)["steps"] == 1


@pytest.mark.parametrize("passes", [2, 3, 4])
def test_leaving_out_lost_rows_doesnt_take_a_vessels_anchor(
    env,  # noqa: F811
    tmp_path,
    monkeypatch,
    passes,
):
    # 15 of its 60 anchor pixels read lost in every transit, which leaves it under
    # ANCHOR_PIXELS. It stays anchored, or nothing would say those rows are lost, and however
    # many passes it gets.
    monkeypatch.setattr(calibrate, "LOST_PASSES", passes)
    fleet = []
    for i in range(3):
        n, rows, vessel = transit(1 + i, "AQM-T", 5.4, (0, 120), i)
        rows = [
            (ts, x, y, 0.6 + 0.1 * (j % 9) if j < 15 else d) for j, (ts, x, y, d) in enumerate(rows)
        ]
        fleet.append((n, rows, vessel))
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    assert segments(env)[("AQM-T", 0)] == (pytest.approx(-4.6, abs=0.06), "anchored")
    assert env.query("SELECT anchor_pixels FROM lake.calibration") == [(60,)]


def test_a_transit_lost_over_one_other_vessel_still_shows_it(env, tmp_path, monkeypatch):  # noqa: F811
    # T's two transits read 1 m over 25 m of survey, too deep to anchor, where only A sounded
    # with it: that pixel leaves the solve once they read lost, and still measures them.
    refs = [
        reference(tmp_path / "10.tif", (0, 240), rows=(4990, 5010)),
        reference(tmp_path / "25.tif", (0, 240), elevation=-25.0, rows=(5090, 5110)),
    ]
    fleet = [
        *(transit(1 + i, "AQM-T", 5.0, (0, 240), i) for i in range(10)),
        *(transit(20 + i, "AQM-T", 1.0, (0, 240), 20 + i, r=5100) for i in range(2)),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
        *(transit(40 + i, "AQM-A", 24.5, (0, 240), 40 + i, r=5100) for i in range(3)),
    ]
    for n, rows, vessel in fleet:
        put(env, n, rows, vessel)
    env.run("noaa")
    monkeypatch.setattr("grid.reference.coops_separation", lambda: lambda lon, lat: 0.0)
    with open_store(env.store) as con:
        untided(con)
        calibrate.run(con, refs)
    assert env.query("SELECT count(*) FROM lake.calibration_outliers") == [(2,)]
    assert {round(raw) for _, _, raw, c in corrected(env, "depth_raw, lost_bottom") if c} == {1}


def test_a_transit_counts_once_across_the_pixels_the_solve_keeps():
    # B's file crosses A at one pixel, and at three others only a lost row of C's.
    con = duckdb.connect()
    con.execute(
        """CREATE TEMP TABLE cal_obs AS SELECT * FROM (VALUES
          (1, 1, 1, 'A', 10, 5.0, false), (1, 1, 1, 'B', 20, 5.0, false),
          (1, 2, 2, 'B', 20, 5.0, false), (1, 2, 2, 'C', 30, 1.0, true),
          (1, 3, 3, 'B', 20, 5.0, false), (1, 3, 3, 'C', 30, 1.0, true),
          (1, 4, 4, 'B', 20, 5.0, false), (1, 4, 4, 'C', 30, 1.0, true))
          t(tile_id, py, px, vessel, file_id, m, lost)"""
    )
    con.execute(
        """CREATE TEMP TABLE file_units AS SELECT * FROM (VALUES
          ('A', 10, 0), ('B', 20, 1), ('C', 30, 2)) t(vessel, file_id, unit)"""
    )
    calibrate.crossings(con)
    assert con.execute("SELECT sum(b) FROM xrows WHERE solved AND unit = 1").fetchone() == (1.0,)


def test_a_pixel_shared_only_with_lost_rows_isnt_a_crossing():
    # Two units at each pixel, but B's rows at the first read lost: only the second crosses.
    con = duckdb.connect()
    con.execute(
        """CREATE TEMP TABLE cal_obs AS SELECT * FROM (VALUES
          (1, 1, 1, 'A', 10, 5.0, false), (1, 1, 1, 'B', 20, 1.0, true),
          (1, 2, 2, 'A', 11, 5.0, false), (1, 2, 2, 'B', 21, 5.0, false))
          t(tile_id, py, px, vessel, file_id, m, lost)"""
    )
    con.execute(
        """CREATE TEMP TABLE file_units AS SELECT * FROM (VALUES
          ('A', 10, 0), ('B', 20, 1), ('A', 11, 0), ('B', 21, 1)) t(vessel, file_id, unit)"""
    )
    calibrate.crossings(con)
    assert con.execute("SELECT DISTINCT py FROM xrows WHERE solved").fetchall() == [(2,)]
    assert list(calibrate.crossing_transits(con, 2)) == [1, 1]


def stuck(n, vessel, depth, slot, cols=(0, 240), step=2):
    """A transit reading `depth` wandering a tenth either way, one sounding per `step`
    columns (step 0: sitting still)."""
    rows = [
        (slot * 1200 + i * 10, *at(5000, cols[0] + i * step), depth + 0.1 * (i % 3 - 1))
        for i in range((cols[1] - cols[0]) // 2)
    ]
    return n, rows, vessel


@pytest.mark.parametrize(
    "case, runs",
    [
        ("moving", 1),  # 120 soundings over 2 km
        ("moored", 0),  # 120 soundings where it lies
        ("approach", 0),  # reading lost but unsteady over 1 km, then where it lies
        ("short", 0),  # 88 soundings: 59 steady once the window fills, one under STUCK_RUN
    ],
)
def test_a_stuck_run_must_last_and_go_somewhere(env, tmp_path, monkeypatch, case, runs):  # noqa: F811
    # Over a seabed with relief, where lost readings that aren't a stuck run are kept.
    monkeypatch.setattr(calibrate, "FLAT_RELIEF_M", 0)
    lost = {
        "moving": stuck(20, "AQM-T", 0.8, 20),
        "moored": stuck(20, "AQM-T", 0.8, 20, step=0),
        "approach": (
            20,
            [(24000 + i * 10, *at(5000, i * 2), 2.5 - 0.02 * i) for i in range(60)]
            + [(24600 + i * 10, *at(5000, 120), 0.8 + 0.1 * (i % 3 - 1)) for i in range(120)],
            "AQM-T",
        ),
        "short": stuck(20, "AQM-T", 0.8, 20, cols=(0, 176)),
    }[case]
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        lost,
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(runs,)]


@pytest.mark.parametrize(
    "good, share, months, runs",
    [
        (10, 0.05, 0, 1),  # one transit lost in 11: its stuck run alone
        (10, 0.5, 0, 0),  # no month at STUCK_SHARE: not looked for
        (3, 0.05, 4, 0),  # one in 4: the month's files, and the run is its file's row
    ],
)
def test_a_month_mostly_lost_is_set_aside(env, tmp_path, monkeypatch, good, share, months, runs):  # noqa: F811
    monkeypatch.setattr(calibrate, "MONTH_PIXELS", 1)
    monkeypatch.setattr(calibrate, "STUCK_SHARE", share)
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(good)),
        stuck(20, "AQM-T", 0.8, 20),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    # A month's files are a row each in its tile, beside a stuck run's own.
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(months + runs,)]


def test_a_month_is_set_aside_only_in_the_tiles_it_read_lost(env, tmp_path, monkeypatch):  # noqa: F811
    # T's month: lost on half its pixels here, true over the survey in the next tile, a
    # third lost across both. The file that crosses into the next tile keeps its soundings
    # there; here, the month's files are set aside.
    monkeypatch.setattr(calibrate, "MONTH_PIXELS", 1)
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 1.0)
    here, beyond = (0, 240), (cells.BASE, cells.BASE + 480)
    refs = tmp_path / "refs"
    refs.mkdir()
    reference(refs / "here.tif", here)
    reference(refs / "beyond.tif", beyond)
    _, lost, _ = stuck(0, "AQM-T", 0.8, 20)
    _, true, _ = transit(0, "AQM-T", 5.4, beyond, 21)
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, here, i) for i in range(2)),
        stuck(10, "AQM-T", 0.8, 10),
        (20, lost + true, "AQM-T"),
        *(transit(30 + i, "AQM-A", 9.5, here, 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, str(refs), monkeypatch)
    assert {t for (t,) in env.query("SELECT DISTINCT tile_id FROM lake.lost_runs")} == {TILE}
    crossing = env.query(
        """SELECT p.tile_id, bool_and(p.lost_bottom), bool_or(p.lost_bottom)
        FROM corrected_points_in((SELECT any_value(cell_id) FROM lake.points), [], 0, 10800) p
        JOIN lake.files f USING (file_id) WHERE ends_with(f.key, '_20_pointData.csv')
        GROUP BY 1 ORDER BY 1"""
    )
    assert crossing == [(TILE, True, True), (TILE + 1, False, False)]
    # From a store whose month had no tile, the next tile's soundings come back stale.
    with open_store(env.store) as con:
        con.execute(
            "DELETE FROM lake.lost_runs; DELETE FROM lake.tile_changes;"
            " INSERT INTO lake.lost_runs SELECT content_hash, vessel, NULL, time_min, time_max"
            " FROM lake.files WHERE ends_with(key, '_20_pointData.csv')"
        )
        calibrate.run(con, [str(refs)])
    assert (TILE + 1,) in env.query("SELECT DISTINCT tile_id FROM lake.tile_changes")


def test_lost_runs_set_aside_the_soundings_each_one_holds(env):  # noqa: F811
    # Two vessels' files over three days, a sounding every 20 minutes in one tile and then
    # the next, under runs that overlap, nest, cross midnight, share a day with another
    # stretch, end on a sounding, hold in the next tile, or in every tile, and one of B's
    # content on A's times.
    for n, vessel in ((1, "AQM-A"), (2, "AQM-B")):
        rows = [(i * 1200, *at(5000, (i // 3 % 2) * cells.BASE + i % 3), 5.0) for i in range(216)]
        put_dated(env, n, rows, vessel)
    env.run("noaa")
    day = timedelta(days=1)
    t = T0.replace(hour=0) + day  # midnight after the first sounding
    runs = [
        ("A", TILE, t - timedelta(hours=1), t + timedelta(hours=1)),
        ("A", TILE, t + timedelta(minutes=30), t + timedelta(hours=2)),
        ("A", TILE, t + timedelta(minutes=110), t + timedelta(minutes=115)),
        ("A", TILE, t + timedelta(hours=4), t + timedelta(hours=5)),
        ("A", TILE + 1, t + timedelta(hours=10), t + timedelta(hours=12)),
        ("A", None, t + day + timedelta(hours=5), t + day + timedelta(hours=6)),
        ("A", TILE, t + day + timedelta(hours=3), t + day + timedelta(hours=3)),
        ("B", TILE, t + timedelta(hours=20), t + timedelta(hours=23)),
    ]
    with open_store(env.store) as con:
        content = dict(
            con.execute("SELECT right(vessel, 1), content_hash FROM lake.files").fetchall()
        )
        for owner, tile, t0, t1 in runs:
            con.execute(
                "INSERT INTO lake.lost_runs VALUES (?, 'AQM-A', ?, ?, ?)",
                [content[owner], tile, t0, t1],
            )
    got = corrected(env, "tile_id, lost_bottom")
    want = [
        (
            u,
            at_,
            tile,
            u == "AQM-A"
            and any(
                o == "A" and (r is None or r == tile) and t0 <= at_ <= t1 for o, r, t0, t1 in runs
            ),
        )
        for u, at_, tile, _ in got
    ]
    assert len(got) == 432 and 10 < sum(lost for *_, lost in got) < 100 and got == want


# Each sounding against every changed run of its file's content: the query the merged runs
# replace, which finds the same tiles.
PAIRWISE_RUN_TILES = """
SELECT DISTINCT p.tile_id FROM lake.points p JOIN lake.files f USING (file_id)
JOIN ((SELECT * FROM old_runs EXCEPT SELECT * FROM lake.lost_runs)
  UNION ALL (SELECT * FROM lake.lost_runs EXCEPT SELECT * FROM old_runs)) r
ON r.content_hash = f.content_hash AND (r.tile_id IS NULL OR r.tile_id = p.tile_id)
  AND p.time BETWEEN r.t_start AND r.t_end
"""


@pytest.mark.parametrize(
    "old, new, want",
    [
        ([], [0, 1, 2], {TILE}),  # overlapping and nested, all in the first tile
        ([], [3], set()),  # in the next tile while the file sounds this one
        ([], [4], {TILE + 1}),
        ([], [5], {TILE, TILE + 1}),  # no tile: every tile it covers
        ([0, 1, 4], [0, 1, 4], set()),  # nothing changed
        ([0, 4], [1], {TILE, TILE + 1}),  # one gone, one come
        ([2, 3], [2], set()),  # the one gone held no soundings
    ],
)
# Every tile at once, and a tile a run.
@pytest.mark.parametrize("run_points", [calibrate.RUN_POINTS, 1])
def test_changed_runs_mark_the_tiles_whose_soundings_they_hold(
    env,  # noqa: F811
    monkeypatch,
    old,
    new,
    want,
    run_points,
):
    monkeypatch.setattr(calibrate, "RUN_POINTS", run_points)
    # A sounding every 20 minutes, three in one tile then three in the next.
    rows = [(i * 1200, *at(5000, (i // 3 % 2) * cells.BASE + i % 3), 5.0) for i in range(72)]
    put_dated(env, 1, rows, "AQM-A")
    env.run("noaa")
    h = timedelta(hours=1)
    runs = [
        (TILE, T0 + 0 * h, T0 + 2 * h),
        (TILE, T0 + 1 * h, T0 + 3 * h),
        (TILE, T0 + 1.5 * h, T0 + 1.6 * h),
        (TILE + 1, T0, T0 + timedelta(minutes=40)),  # the first three soundings: this tile's
        (TILE + 1, T0 + 5 * h, T0 + 6 * h),
        (None, T0 + 10 * h, T0 + 12 * h),
    ]
    with open_store(env.store) as con:
        [(content,)] = con.execute("SELECT content_hash FROM lake.files").fetchall()
        con.execute("CREATE TEMP TABLE old_runs AS SELECT * FROM lake.lost_runs WITH NO DATA")
        for table, picks in (("old_runs", old), ("lake.lost_runs", new)):
            for i in picks:
                con.execute(
                    f"INSERT INTO {table} VALUES (?, 'AQM-A', ?, ?, ?)", [content, *runs[i]]
                )
        calibrate.changed_run_tiles(con)
        got = {t for (t,) in con.execute("FROM run_tiles").fetchall()}
        assert got == {t for (t,) in con.execute(PAIRWISE_RUN_TILES).fetchall()} == want


def test_a_sounding_under_a_tile_run_and_a_run_with_no_tile_comes_out_once(env):  # noqa: F811
    # A store not yet recalibrated keeps a run with no tile beside the tile's own runs that
    # cover the same soundings, both across midnight: each sounding still comes out once.
    put_dated(env, 1, [(i * 1200, *at(5000, i % 3), 5.0) for i in range(216)], "AQM-A")
    env.run("noaa")
    t = T0.replace(hour=0) + timedelta(days=1)
    runs = [
        (TILE, t - timedelta(hours=1), t + timedelta(hours=2)),
        (TILE, t + timedelta(hours=1), t + timedelta(hours=3)),
        (None, t - timedelta(minutes=30), t + timedelta(hours=4)),
        (None, t + timedelta(hours=3), t + timedelta(hours=5)),
    ]
    with open_store(env.store) as con:
        con.executemany(
            "INSERT INTO lake.lost_runs SELECT content_hash, 'AQM-A', ?, ?, ? FROM lake.files",
            runs,
        )
    got = corrected(env, "lost_bottom")
    both = [at_ for _, at_, _ in got if t <= at_ <= t + timedelta(hours=2)]
    assert len(got) == 216 and len({at_ for _, at_, _ in got}) == 216 and len(both) == 7
    assert got == [(u, at_, any(t0 <= at_ <= t1 for _, t0, t1 in runs)) for u, at_, _ in got]


def test_a_run_with_no_tile_holds_in_every_tile_until_recalibration(env, tmp_path, monkeypatch):  # noqa: F811
    # An upgrade reaches the overlay without a calibrate, and the overlay reads these too.
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    with open_store(env.store) as con:
        con.execute(
            "DELETE FROM lake.lost_runs; INSERT INTO lake.lost_runs"
            " SELECT content_hash, vessel, NULL, time_min, time_max FROM lake.files"
        )
    assert all(lost for _, _, lost in corrected(env, "lost_bottom"))


def test_a_tile_too_thin_to_judge_takes_the_months_verdict(env, tmp_path, monkeypatch):  # noqa: F811
    # T's month reads half lost here, and the file carries on into a tile with no survey,
    # where its readings can't be judged at all: its month is set aside there too.
    monkeypatch.setattr(calibrate, "MONTH_PIXELS", 20)
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 1.0)
    _, lost, _ = stuck(0, "AQM-T", 0.8, 20)
    _, beyond, _ = transit(0, "AQM-T", 0.8, (cells.BASE, cells.BASE + 240), 21)
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(2)),
        stuck(10, "AQM-T", 0.8, 10),
        (20, lost + beyond, "AQM-T"),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    assert {t for (t,) in env.query("SELECT DISTINCT tile_id FROM lake.lost_runs")} == {
        TILE,
        TILE + 1,
    }


def test_a_month_is_set_aside_only_in_its_month(env, tmp_path, monkeypatch):  # noqa: F811
    # A file running from last month into this one, in one tile: lost last month, true in
    # this. Its soundings this month are kept.
    monkeypatch.setattr(calibrate, "MONTH_PIXELS", 1)
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 1.0)
    ref = reference(tmp_path / "ref.tif", (0, 480))
    month = datetime(T0.year, T0.month, 1)
    start = (month - T0).total_seconds()
    _, lost, _ = stuck(0, "AQM-T", 0.8, 0)
    _, true, _ = transit(0, "AQM-T", 5.4, (240, 480), 0)
    lost = [(start - 3600 + ts, x, y, d) for ts, x, y, d in lost]
    true = [(start + 60 + ts, x, y, d) for ts, x, y, d in true]
    # Pixels it read true on both sides of the month's end: those medians carry nothing on.
    _, berth, _ = transit(0, "AQM-T", 5.4, (300, 360), 0)
    lost = [(start - 7200 + ts, x, y, d) for ts, x, y, d in berth] + lost
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 480), i) for i in range(2)),
        (20, lost + true, "AQM-T"),
        *(transit(30 + i, "AQM-A", 9.5, (0, 480), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, ref, monkeypatch)
    got = env.query(
        """SELECT p.time >= $month, bool_and(p.lost_bottom), bool_or(p.lost_bottom)
        FROM corrected_points_in((SELECT any_value(cell_id) FROM lake.points), [], 0, 10800) p
        JOIN lake.files f USING (file_id) WHERE ends_with(f.key, '_20_pointData.csv')
        GROUP BY 1 ORDER BY 1""",
        {"month": month},
    )
    assert got == [(False, True, True), (True, False, False)]


def test_a_month_covers_the_visits_its_medians_hold(env, tmp_path, monkeypatch):  # noqa: F811
    # A file true over half its pixels last month, and true once then lost three times over
    # the other half on either side of the month's end. Those medians read lost and are
    # dated by the true visit, last month, so the set-aside runs on to the lost readings
    # this month. No vessel is searched: the month's rule alone sets them aside.
    monkeypatch.setattr(calibrate, "MONTH_PIXELS", 1)
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 2.0)
    ref = reference(tmp_path / "ref.tif", (0, 480))
    month = datetime(T0.year, T0.month, 1)
    start = (month - T0).total_seconds()
    _, true, _ = transit(0, "AQM-T", 5.4, (0, 480), 0)
    rows = [(start - 3600 + ts, x, y, d) for ts, x, y, d in true]
    for visit in range(3):
        _, lost, _ = stuck(0, "AQM-T", 0.8 + visit * 0.3, 0)
        rows += [(start + 3600 * (1 + visit) + ts, x, y, d) for ts, x, y, d in lost]
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 480), i) for i in range(2)),
        (20, rows, "AQM-T"),
        *(transit(30 + i, "AQM-A", 9.5, (0, 480), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, ref, monkeypatch)
    got = env.query(
        """SELECT bool_and(p.lost_bottom)
        FROM corrected_points_in((SELECT any_value(cell_id) FROM lake.points), [], 0, 10800) p
        JOIN lake.files f USING (file_id)
        WHERE ends_with(f.key, '_20_pointData.csv') AND p.time >= $month""",
        {"month": month},
    )
    assert got == [(True,)]


def test_a_short_stretch_over_flat_water_is_kept(env, tmp_path, monkeypatch):  # noqa: F811
    # Three lost readings in each 12 of T's, under 20 m end to end: a shoal of fish, not a
    # stretch.
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 0)
    n, rows, vessel = stuck(20, "AQM-T", 5.4, 20, step=1)
    rows = [(ts, x, y, 0.8 if i % 12 < 3 else d) for i, (ts, x, y, d) in enumerate(rows)]
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        (n, rows, vessel),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(0,)]


@pytest.mark.parametrize("wander", [0, 4])
def test_lost_readings_at_a_mooring_over_flat_water_are_kept(env, tmp_path, monkeypatch, wander):  # noqa: F811
    # Searched, lost and over the flat survey, and going nowhere, or no faster than its GPS
    # wanders: a slip the survey missed.
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 0)
    n, rows, vessel = stuck(20, "AQM-T", 0.8, 20, step=0)
    rows = [(ts, *at(5000, 120 + wander * (i % 2)), d) for i, (ts, _, _, d) in enumerate(rows)]
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        (n, rows, vessel),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(0,)]


@pytest.mark.parametrize("relief, set_aside", [(calibrate.FLAT_RELIEF_M, True), (0, False)])
# A batch of each file alone finds the same stretches as all of a vessel's files at once.
@pytest.mark.parametrize("search", [calibrate.SEARCH_POINTS, 1])
def test_lost_readings_that_wander_over_flat_water_are_set_aside(
    env,  # noqa: F811
    tmp_path,
    monkeypatch,
    relief,
    set_aside,
    search,
):
    # T's month reads true but for one transit's stretches of 8 readings at 0.4 to 1.4 m,
    # never a stuck run and a few percent of its pixels: over the flat survey, they're set
    # aside and the readings between them kept; over relief, all of them are kept.
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 0.01)
    monkeypatch.setattr(calibrate, "FLAT_RELIEF_M", relief)
    monkeypatch.setattr(calibrate, "SEARCH_POINTS", search)
    n, rows, vessel = transit(20, "AQM-T", 5.4, (0, 240), 20)
    rows = [
        (ts, x, y, 0.4 + 0.2 * (i % 6) if i % 40 < 8 else d) for i, (ts, x, y, d) in enumerate(rows)
    ]
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        (n, rows, vessel),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    got = {
        (raw < 2, c) for u, _, raw, c in corrected(env, "depth_raw, lost_bottom") if u == "AQM-T"
    }
    assert got == ({(True, True), (False, False)} if set_aside else {(True, False), (False, False)})


# A batch of each file alone finds the same run as all of a vessel's files at once.
@pytest.mark.parametrize("search", [calibrate.SEARCH_POINTS, 1])
def test_a_stuck_run_holds_through_a_stray_reading(env, tmp_path, monkeypatch, search):  # noqa: F811
    # One reading in 15 jumps to 1.6 m: still lost, and two to a window, under its top tenth.
    monkeypatch.setattr(calibrate, "SEARCH_POINTS", search)
    n, rows, vessel = stuck(20, "AQM-T", 0.8, 20)
    rows = [(ts, x, y, 1.6 if i % 15 == 7 else d) for i, (ts, x, y, d) in enumerate(rows)]
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        (n, rows, vessel),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(1,)]


# One read of the tile for both vessels finds the runs a read per vessel does.
@pytest.mark.parametrize("read", [calibrate.SEARCH_READ, 1])
def test_vessels_searched_in_one_read_keep_their_own_runs(env, tmp_path, monkeypatch, read):  # noqa: F811
    monkeypatch.setattr(calibrate, "SEARCH_READ", read)
    monkeypatch.setattr(calibrate, "FLAT_RELIEF_M", 0)
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        stuck(20, "AQM-T", 0.8, 20),
        *(transit(40 + i, "AQM-U", 5.4, (0, 240), 40 + i) for i in range(10)),
        stuck(50, "AQM-U", 0.8, 60),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    runs = env.query("SELECT vessel, tile_id, t_start, t_end FROM lake.lost_runs ORDER BY ALL")
    assert [(v, t) for v, t, *_ in runs] == [("AQM-T", TILE), ("AQM-U", TILE)]
    # Each run in its own vessel's file's time.
    assert all((v == "AQM-T") == (t0 < T0 + timedelta(seconds=40 * 1200)) for v, _, t0, _ in runs)


def test_stuck_runs_are_searched_where_a_vessel_holds_only_held_depths(env, monkeypatch):  # noqa: F811
    # Two searched vessels over two tiles: B has medians only in the first, and A only in
    # the second, so each tile is searched for both.
    second = TILE + 1
    put(env, 1, [(i, *at(5000, i), 5.0) for i in range(10)], "AQM-A")
    put(env, 2, [(i, *at(5000, cells.BASE + i), 5.0) for i in range(10)], "AQM-A")
    put(env, 3, [(i, *at(5000, i), 5.0) for i in range(10)], "AQM-B")
    put(env, 4, [(i, *at(5000, cells.BASE + i), 5.0) for i in range(10)], "AQM-B")
    env.run("noaa")
    with open_store(env.store) as con:
        con.execute(
            "CREATE TEMP TABLE cal_obs AS SELECT * FROM (VALUES (?, 'AQM-A'), (?, 'AQM-B'))"
            " t(tile_id, vessel)",
            [second, TILE],
        )
        con.execute(
            "CREATE TEMP TABLE stuck_vessels AS SELECT 'AQM-A' AS vessel UNION SELECT 'AQM-B'"
        )
        reads = [(t, [v for v, _ in vessels]) for _, t, vessels in calibrate.stuck_reads(con)]
        # A tile is read once for both, unless they're too many soundings for one read.
        assert reads == [(t, ["AQM-A", "AQM-B"]) for t in (TILE, second)]
        monkeypatch.setattr(calibrate, "SEARCH_READ", 15)
        reads = [(t, [v for v, _ in vessels]) for _, t, vessels in calibrate.stuck_reads(con)]
        assert reads == [(t, [v]) for t in (TILE, second) for v in ("AQM-A", "AQM-B")]
        monkeypatch.setattr(calibrate, "SEARCH_READ", 10**9)
        monkeypatch.setattr(calibrate, "SEARCH_VESSELS", 1)
        reads = [(t, [v for v, _ in vessels]) for _, t, vessels in calibrate.stuck_reads(con)]
    assert reads == [(t, [v]) for t in (TILE, second) for v in ("AQM-A", "AQM-B")]


def test_stuck_run_windows_order_soundings_the_same_every_time():
    # Soundings of one file can share a time and depth: ordered by those alone, which of
    # them a window holds, and so the runs found, could change from run to run.
    orders = re.findall(
        r"ORDER BY ([^)\n]*?)(?:\s+ROWS|\)|\n)",
        "\n".join((*calibrate.SEARCH, calibrate.STUCK, calibrate.FLAT)),
    )
    assert len(orders) == 5 and all(o.strip() == "time, raw, row" for o in orders), orders


def test_a_sounder_holding_one_depth_is_a_stuck_run(env, tmp_path, monkeypatch):  # noqa: F811
    # It wanders, then holds 0.8 m to the centimetre for its last 70 soundings, over 1 km:
    # QC's flatline, unconfirmed, and still part of the run. Calibration's pixels leave the
    # flatline out, so the month's share is the wandering half's.
    monkeypatch.setattr(calibrate, "STUCK_SHARE", 0.01)
    n, rows, vessel = stuck(20, "AQM-T", 0.8, 20)
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        (n, [(ts, x, y, 0.8 if i >= 50 else d) for i, (ts, x, y, d) in enumerate(rows)], vessel),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    assert (
        env.query(
            "SELECT count(*) FROM lake.qc_flags WHERE reason = 'flatline' AND flag = 'unconfirmed'"
        )[0][0]
        > 60
    )
    assert env.query("SELECT count(*) FROM lake.lost_runs") == [(1,)]


@pytest.mark.parametrize("crowd, found", [(3, False), (99, True)])
def test_shoaled_water_isnt_a_lost_bottom(env, tmp_path, monkeypatch, crowd, found):  # noqa: F811
    # Four vessels reading 0.5 m shallow cross a bank that shoaled to 3 m on the far side of
    # a survey that still charts 10 m: each reads 2.5 m there, for 100 soundings. With the
    # crowd as the seabed they read as they should; against the survey alone, each lost it.
    monkeypatch.setattr(calibrate, "CROWD_VESSELS", crowd)
    ref = reference(tmp_path / "ref.tif", (0, 480))
    fleet = []
    for v in range(4):
        for t in range(3):
            n, rows, vessel = transit(1 + 3 * v + t, f"AQM-{v}", 9.5, (0, 480), 3 * v + t)
            rows = [(ts, x, y, d - 7.0 if i >= 140 else d) for i, (ts, x, y, d) in enumerate(rows)]
            fleet.append((n, rows, vessel))
    calibrated(env, fleet, ref, monkeypatch)
    assert (env.query("SELECT count(*) FROM lake.lost_runs")[0][0] > 0) == found


def test_a_bank_crossed_before_the_sounder_sticks_isnt_in_the_run(env, tmp_path, monkeypatch):  # noqa: F811
    # A bank 2.5 m deep, which three vessels sound, on a survey that charts 10 m. T crosses it
    # reading true, then its sounder sticks at the same reading over the 10 m beyond: the
    # readings that make its first steady window read true, and stay out of the run.
    ref = reference(tmp_path / "ref.tif", (0, 240))
    fleet = []
    for v in "ABCT":
        for t in range(3):
            n, rows, vessel = transit(
                10 * "ABCT".index(v) + t + 1, f"AQM-{v}", 9.5, (0, 240), 4 * t + "ABCT".index(v)
            )
            fleet.append(
                (
                    n,
                    [(ts, x, y, 2.0 if i < 30 else d) for i, (ts, x, y, d) in enumerate(rows)],
                    vessel,
                )
            )
    n, rows, vessel = stuck(50, "AQM-T", 2.0, 40)
    fleet.append((n, rows, vessel))
    calibrated(env, fleet, ref, monkeypatch)
    # Its 120 soundings 10 s apart, the first 30 over the bank: the run is the last 90.
    assert env.query("SELECT epoch(t_end - t_start) FROM lake.lost_runs") == [(890.0,)]


def test_a_stuck_run_follows_its_soundings_to_a_copy(env, tmp_path, monkeypatch):  # noqa: F811
    fleet = [
        *(transit(1 + i, "AQM-T", 5.4, (0, 240), i) for i in range(10)),
        stuck(20, "AQM-T", 0.8, 20),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, fleet, reference(tmp_path / "ref.tif", (0, 240)), monkeypatch)
    before = sum(c for u, _, c in corrected(env, "lost_bottom") if u == "AQM-T")
    with open_store(env.store) as con:
        old = con.execute(
            "SELECT file_id FROM lake.files f JOIN lake.lost_runs USING (content_hash)"
        ).fetchone()[0]
        new = con.execute("SELECT max(file_id) + 1 FROM lake.files").fetchone()[0]
        con.execute(
            "INSERT INTO lake.files SELECT * REPLACE ($new AS file_id, key || '.copy' AS key)"
            " FROM lake.files WHERE file_id = $old",
            {"new": new, "old": old},
        )
        con.execute("UPDATE lake.files SET status = 'withdrawn' WHERE file_id = $old", {"old": old})
        ingest.take_over(con, old, new)
    assert (
        before > 60
        and sum(c for u, _, c in corrected(env, "lost_bottom") if u == "AQM-T") == before
    )


def test_stuck_runs_from_another_calibration_arent_current(env, tmp_path, monkeypatch):  # noqa: F811
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    with open_store(env.store) as con:
        assert calibrate.runs_current(con)
        # As an older build's calibration leaves it.
        con.execute("UPDATE lake.calibration SET offset_m = offset_m + 0.1")
        assert not calibrate.runs_current(con)
    # So `grid cells` waits for `grid calibrate`, rather than build on stale runs.
    with pytest.raises(SystemExit, match="grid calibrate"):
        cli.main(["--store", str(env.store.root), "cells"])


def test_stuck_runs_are_current_for_an_offset_the_store_rounds_its_own_way(env):  # noqa: F811
    # The store keeps this offset as -1.79755878 where numpy's single precision is
    # -1.79755867: the runs are found under the offset as the store holds it.
    env.run("noaa")
    row = ("AQM-T", 0, None, None, -1.7975586593173563, 0.1, "anchored", 100, 5, 0)
    with open_store(env.store) as con:
        calibrate.publish(con, [row])
        assert calibrate.runs_current(con)
    # And so it stays once the store is reopened, and its inlined rows are flushed to Parquet.
    with open_store(env.store) as con:
        assert calibrate.runs_current(con)
        catalog.flush_inlined(con)
        assert calibrate.runs_current(con)
    with open_store(env.store) as con:
        assert calibrate.runs_current(con)


@pytest.mark.parametrize("constant", ["FLAT_RELIEF_M", "ANCHOR_UNCERTAINTY_M"])
def test_stuck_runs_from_another_flat_water_rule_arent_current(
    env,  # noqa: F811
    tmp_path,
    monkeypatch,
    constant,
):
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    monkeypatch.setattr(calibrate, constant, getattr(calibrate, constant) + 0.1)
    with open_store(env.store) as con:
        assert not calibrate.runs_current(con)


def test_stuck_runs_from_another_search_arent_current(env, tmp_path, monkeypatch):  # noqa: F811
    # The soundings a search reads are part of its rule, as its windows are.
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    soundings, judged = calibrate.SEARCH
    monkeypatch.setattr(calibrate, "SEARCH", (soundings.replace("'noisy'", "'noisy', 'x'"), judged))
    with open_store(env.store) as con:
        assert not calibrate.runs_current(con)


def test_a_recalibration_leaves_changed_tiles_to_rebuild(env, tmp_path, monkeypatch):  # noqa: F811
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    with open_store(env.store) as con:
        cells.build(con)
        rows = con.execute("SELECT * FROM lake.calibration").fetchall()
        # AQM-A's offset moves well past its standard error.
        moved = [
            (v, seg, s0, s1, o - 1.0 if v == "AQM-A" else o, *rest)
            for v, seg, s0, s1, o, *rest in rows
        ]
        assert calibrate.publish(con, moved, accept_losses=True) > 0
        changed = cells.changed(con)
        cells.build(con, changed)
        cells.done(con, changed)
        # Rebuilding the changed tiles alone makes the cells current for the overlay.
        assert con.execute("SELECT value FROM lake.store_meta WHERE key = 'cells'").fetchone()[
            0
        ] == cells.inputs(con)


def test_a_store_from_before_lost_bottom_marks_no_tiles(env, tmp_path, monkeypatch):  # noqa: F811
    calibrated(env, FLEET, reference(tmp_path / "ref.tif", (0, 110)), monkeypatch)
    with open_store(env.store) as con:
        # As the migration leaves an older store's rows.
        con.execute("UPDATE lake.file_offsets SET lost_bottom = NULL")
        assert calibrate.assign(con) == 0


def test_a_too_deep_segment_publishes_no_shoals(env, tmp_path, monkeypatch):  # noqa: F811
    # A reads 4 m deep, and one of its soundings is a spike shoaler than its track: an
    # unconfirmed shoal, at a depth that is 4 m too deep.
    deep = [transit(1 + i, "AQM-A", 14.0, (0, 240), i) for i in range(3)]
    n, rows, v = deep[0]
    t, lon, lat, _ = rows[20]
    rows = [*rows[:20], (t, lon, lat, 7.0), *rows[21:]]
    fleet = [(n, rows, v), *deep[1:], *FLEET[3:]]
    calibrated(env, fleet, reference(tmp_path / "r.tif", (0, 110)), monkeypatch)
    assert segments(env)[("AQM-A", 0)][1] == "rejected"
    with open_store(env.store) as con:
        cells.build(con)
    assert env.query("SELECT count(*) FROM lake.shoals WHERE abs(lon - ?) < 1e-9", [lon]) == [(0,)]


def test_a_stray_transit_stays_uncalibrated_in_a_copy(env, tmp_path, monkeypatch):  # noqa: F811
    ref = reference(tmp_path / "ref.tif", (0, 240), rows=(4990, 5110))
    tug = [
        *(transit(1 + i, "AQM-T", 10.3, (0, 110), i, r=5100) for i in range(2)),
        *(transit(10 + i, "AQM-T", 5.4, (0, 240), 10 + i) for i in range(10)),
        *(transit(30 + i, "AQM-A", 9.5, (0, 240), 30 + i) for i in range(3)),
    ]
    calibrated(env, tug, ref, monkeypatch)
    [(old,)] = env.query("SELECT min(file_id) FROM lake.calibration_outliers")
    # Ingest moves a withdrawn file's soundings to an identical copy under a new file id.
    with open_store(env.store) as con:
        new = con.execute("SELECT max(file_id) + 1 FROM lake.files").fetchone()[0]
        con.execute(
            "INSERT INTO lake.files SELECT * REPLACE ($new AS file_id, key || '.copy' AS key)"
            " FROM lake.files WHERE file_id = $old",
            {"new": new, "old": old},
        )
        con.execute("UPDATE lake.files SET status = 'withdrawn' WHERE file_id = $old", {"old": old})
        ingest.take_over(con, old, new)
        calibrate.assign(con)
    for u, _, raw, _, ofs, depth in corrected(env):
        if u == "AQM-T" and raw > 10:
            assert ofs is None and depth == raw


def test_a_day_with_a_missing_prediction_is_asked_for_again(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")

    def holed(requests):
        return [
            [[t, None if i == 24 else h] for i, (t, h) in enumerate(s)] for s in levels(requests)
        ]

    later = date(2027, 1, 1)
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, holed, version="v1", today=later)
        assert con.execute("SELECT count(*) FROM lake.tide_levels").fetchone() == (0,)
        assert tide.build(con, stations, list, residuals, levels, version="v1", today=later) == 1
        assert con.execute("SELECT count(*) FROM lake.tide_levels").fetchone() == (48,)


def test_an_outage_keeps_a_months_observed_levels(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    soon = date(2026, 10, 20)

    def refused(gauge, month):
        raise OSError("HTTP Error 403: Forbidden")

    with open_store(env.store) as con:
        tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=soon)
        tide.build(con, stations, lambda: gauges, refused, levels, version="v1", today=soon)
        assert con.execute("SELECT DISTINCT method FROM lake.tide_levels").fetchall() == [
            ("observed",)
        ]


def test_a_new_cell_that_takes_levels_already_made_marks_its_tile(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    later = date(2027, 1, 1)
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1", today=later)
    # The same day, 3 km away: a new tide cell of the same station.
    put(env, 2, [(60, lon + 0.03, lat, 6.0)], "AQM-2")
    env.run("noaa")
    with open_store(env.store) as con:
        cells.build(con)
        assert tide.build(con, stations, list, residuals, levels, version="v1", today=later) == 0
        assert cells.changed(con) == [TILE]


def test_a_failed_fine_raster_keeps_no_coarse_samples(env, tmp_path, monkeypatch):  # noqa: F811
    refs = tmp_path / "refs"
    refs.mkdir()
    reference(refs / "a_coarse.tif", (0, 110), res=16, elevation=-11.0)
    (refs / "b_fine.tif").write_bytes(b"not a raster")
    calibrated(env, FLEET, str(refs), monkeypatch)
    assert env.query("SELECT count(*) FROM lake.reference_pixels") == [(0,)]


def test_a_reference_path_with_no_rasters_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        reference_mod.rasters(str(tmp_path / "unmounted"), (0, 0, 1, 1), {})


def test_a_station_with_no_license_type_is_still_credited(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    unknown = [
        {**s, "license": None, "attribution": "Unlabelled station"} if s["id"] == "far" else s
        for s in stations()
    ]
    with open_store(env.store) as con:
        tide.build(con, lambda: unknown, list, residuals, levels, version="v1")
        assert "Unlabelled station" in overlay.attribution(con)


@pytest.mark.parametrize(
    "status, offset, se, transit, expected, seabed",
    [
        ("rejected", 3.4, 0.3, None, (True, False), 8.0),  # past the bound, however uncertain
        ("rejected", 2.5, 0.6, None, (True, False), 8.0),  # too uncertain to apply, but surely deep
        ("uncalibrated", 0.3, 0.2, None, (False, False), 8.0),  # within noise of zero
        ("uncalibrated", -2.0, 0.2, None, (False, False), 8.0),  # reads shallow: errs safe
        ("anchored", -1.0, 0.05, 2.0, (True, False), 8.0),  # a stray transit measured 2 m deep
        # Stray transits over 8 m of seabed. One reading as a draft would...
        ("anchored", -1.0, 0.05, -2.5, (False, False), 8.0),
        # ...one that lost the bottom: 5 m under its segment, reading 2 m in 8.
        ("anchored", -1.0, 0.05, -6.0, (False, True), 8.0),
        # True among a segment reading 2.6 m deep: shallower than it, but not of the seabed.
        ("anchored", 2.6, 0.05, 0.0, (False, False), 8.0),
        # A sounder moved 3.6 m down, too few transits since to make a step: 4.4 m of 8.
        ("anchored", 0.0, 0.05, -3.6, (False, False), 8.0),
        # A deep draft reading 7 m of 16, its sounder moved 2.5 m: 4.5 m is over half of 7.
        ("anchored", -9.0, 0.05, -11.5, (False, False), 16.0),
        # Calibrated before the seabed was recorded: nothing to judge it by.
        ("anchored", -1.0, 0.05, -6.0, (False, False), None),
    ],
)
def test_files_read_wrong(env, status, offset, se, transit, expected, seabed):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        con.execute(
            "INSERT INTO lake.calibration VALUES ('AQM-1', 0, NULL, NULL, ?, ?, ?, 0, 0, 0)",
            [offset, se, status],
        )
        if transit is not None:
            con.execute(
                "INSERT INTO lake.calibration_outliers"
                " SELECT file_id, vessel, ?, ?, content_hash, ? FROM lake.files",
                [transit, offset, seabed],
            )
        calibrate.assign(con)
    [(x, c)] = env.query(
        "SELECT DISTINCT excluded, lost_bottom FROM corrected_points_in("
        "(SELECT any_value(cell_id) FROM lake.points), [], 0, 10800)"
    )
    assert (x, c) == expected


def test_an_empty_refetch_keeps_a_months_residuals(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat + 0.1}]
    soon = date(2026, 10, 20)
    with open_store(env.store) as con:
        tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=soon)
        # CO-OPS answers "No data was found" during an outage.
        tide.build(con, stations, lambda: gauges, lambda g, m: [], levels, version="v1", today=soon)
        assert con.execute("SELECT DISTINCT method FROM lake.tide_levels").fetchall() == [
            ("observed",)
        ]


def test_a_new_engine_that_cant_predict_keeps_the_levels(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")

    def broken(requests):
        return [[] for _ in requests]

    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1", today=date(2027, 1, 1))
        with pytest.raises(RuntimeError, match="sample days"):
            tide.build(con, stations, list, residuals, broken, version="v2")
        assert con.execute("SELECT count(*) FROM lake.tide_levels").fetchone() == (48,)


def test_a_raster_on_a_datum_never_read_doesnt_hold_its_tile(env, tmp_path, monkeypatch):  # noqa: F811
    refs = tmp_path / "refs"
    refs.mkdir()
    reference(refs / "a_navd88.tif", (0, 110))
    with rasterio.open(
        refs / "b_other.tif",
        "w",
        driver="GTiff",
        width=4,
        height=4,
        count=2,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_bounds(*at(4990, 0, 0, 0), *at(5010, 110, 0, 0), 4, 4),
    ) as d:
        d.write(np.zeros((2, 4, 4), dtype="float32"))
        d.update_tags(VERTICALDATUMWKT='VERTCRS["prvd02"]')
    calibrated(env, FLEET, str(refs), monkeypatch)
    assert env.query("SELECT count(depth) > 0 FROM lake.reference_pixels") == [(True,)]


def test_soundings_awaiting_their_tide_stay_out_of_the_grid(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")

    def blank(requests):
        return [[] for _ in requests]

    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, blank, version="v1", today=date(2027, 1, 1))
        cells.build(con)
    # Its station is in reach but has no level for the day: no cell, rather than a raw depth
    # deeper than chart datum.
    assert env.query("SELECT count(*) FROM lake.cells") == [(0,)]
    [(awaiting,)] = env.query(
        "SELECT awaiting_tide FROM corrected_points_in((SELECT any_value(cell_id) FROM lake.points), [], 0, 10800)"
    )
    assert awaiting


def test_the_overlay_waits_for_tide_to_see_every_area(env, tmp_path):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    with open_store(env.store) as con:
        tide.build(con, stations, list, residuals, levels, version="v1", today=date(2027, 1, 1))
    put(env, 2, [(60, lon + 0.5, lat, 6.0)], "AQM-2")
    env.run("noaa")
    with open_store(env.store) as con:
        cells.build(con)
        with pytest.raises(RuntimeError, match="hasn't seen"):
            overlay.build(con, tmp_path / "out")


def test_a_reference_in_degrees_measures_flatness_in_metres(env, tmp_path, monkeypatch):  # noqa: F811
    w, s = at(4990, 0, 0, 0)
    e, n = at(5010, 220, 0, 0)
    width, height = 800, 80  # cells of about 3 m
    path = tmp_path / "geo.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=width,
        height=height,
        count=2,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_bounds(w, s, e, n, width, height),
        nodata=np.nan,
    ) as d:
        depth = np.full((height, width), -10.0)
        depth[:, -100:] = -30.0  # a trench far east of A's flat survey: relief, if seen
        d.write(np.stack([depth, np.full((height, width), 0.5)]).astype("float32"))
        d.update_tags(VERTICALDATUMWKT='VERTCRS["navd88"]')
    calibrated(env, FLEET, str(path), monkeypatch)
    assert segments(env)[("AQM-A", 0)][1] == "anchored"


def test_a_reference_that_cant_anchor_doesnt_hide_one_that_can(env, tmp_path, monkeypatch):  # noqa: F811
    good = reference(tmp_path / "good.tif", (0, 110))
    steep = tmp_path / "steep"
    steep.mkdir()
    reference(steep / "steep.tif", (0, 110), elevation=-25.0)  # too deep to anchor
    for n, rows, v in FLEET:
        put(env, n, rows, v)
    env.run("noaa")
    monkeypatch.setattr("grid.reference.coops_separation", lambda: lambda lon, lat: 0.0)
    with open_store(env.store) as con:
        untided(con)
        calibrate.run(con, [good, str(steep)])
        # The deep one is as certain; it would win the pixel if picked before the filters.
        con.execute("UPDATE lake.reference_pixels SET uncertainty = 0.1 WHERE depth > 20")
        calibrate.run(con)
    assert segments(env)[("AQM-A", 0)][1] == "anchored"


def test_a_failed_gauge_listing_leaves_the_stations_as_they_were(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    near = {
        "id": "near",
        "lon": lon + 0.05,
        "lat": lat,
        "commercial_use": True,
        "accepted": True,
        "has_datums": True,
        "chart_datum": "MLLW",
    }

    def down():
        raise RuntimeError("CO-OPS listed only 0 water level gauges")

    with open_store(env.store) as con:
        tide.build(con, lambda: [*stations(), near], list, residuals, levels, version="v1")
        before = con.execute("SELECT count(*) FROM lake.tide_levels").fetchone()
        with pytest.raises(RuntimeError, match="listed only"):
            tide.build(con, stations, down, residuals, levels, version="v2")
        assert con.execute(
            "SELECT count(*) FROM lake.tide_stations WHERE station = 'near'"
        ).fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM lake.tide_levels").fetchone() == before


def test_a_station_moves_to_a_nearer_gauge_when_one_is_listed(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    far = [{"id": "g1", "lon": lon + 0.9, "lat": lat}]
    later = date(2027, 1, 1)
    with open_store(env.store) as con:
        tide.build(con, stations, lambda: far, residuals, levels, version="v1", today=later)
        cells.build(con)
        nearer = [*far, {"id": "g2", "lon": lon + 0.2, "lat": lat}]
        tide.build(con, stations, lambda: nearer, residuals, levels, version="v1", today=later)
        [(gauge,)] = con.execute(
            "SELECT gauge FROM lake.tide_stations WHERE station = 'far'"
        ).fetchall()
        assert gauge == "g2"
        assert con.execute("SELECT count(*) FROM lake.tide_levels").fetchone() == (48,)
        assert cells.changed(con) == [TILE]


def test_a_station_the_engine_cant_predict_hands_its_cells_on(env):  # noqa: F811
    lon, lat = at(5000, 0)
    day = 86400
    put(env, 1, [(0, lon, lat, 5.0), (day, lon, lat, 5.1), (-day, lon, lat, 5.2)])
    env.run("noaa")
    near = {
        "id": "near",
        "lon": lon + 0.05,
        "lat": lat,
        "commercial_use": True,
        "accepted": True,
        "has_datums": True,
        "chart_datum": "MLLW",
    }

    def only_far(requests):
        return [s if r["station"] == "far" else [] for r, s in zip(requests, levels(requests))]

    later = date(2027, 1, 1)
    with open_store(env.store) as con:
        tide.build(
            con, lambda: [*stations(), near], list, residuals, only_far, version="v1", today=later
        )
        assert con.execute(
            "SELECT unpredictable FROM lake.tide_stations WHERE station = 'near'"
        ).fetchone() == (True,)
        tide.build(
            con, lambda: [*stations(), near], list, residuals, only_far, version="v1", today=later
        )
    [(station,)] = env.query(
        "SELECT s.station FROM lake.tide_cells JOIN lake.tide_stations s USING (station_id)"
    )
    assert station == "far"
    assert all(h is not None for *_, h, _, _ in corrected(env))


def test_a_gauge_missing_from_a_short_listing_keeps_its_stations(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    both = [{"id": "g1", "lon": lon + 0.2, "lat": lat}, {"id": "g2", "lon": lon + 0.6, "lat": lat}]
    later = date(2027, 1, 1)
    with open_store(env.store) as con:
        tide.build(con, stations, lambda: both, residuals, levels, version="v1", today=later)
        tide.build(con, stations, lambda: both[1:], residuals, levels, version="v1", today=later)
        assert con.execute(
            "SELECT gauge FROM lake.tide_stations WHERE station = 'far'"
        ).fetchone() == ("g1",)


def test_a_past_months_first_empty_answer_leaves_it_open(env):  # noqa: F811
    lon, lat = at(5000, 0)
    put(env, 1, [(0, lon, lat, 5.0)])
    env.run("noaa")
    gauges = [{"id": "g1", "lon": lon + 0.2, "lat": lat}]
    later = date(2027, 1, 1)
    with open_store(env.store) as con:
        tide.build(
            con, stations, lambda: gauges, lambda g, m: [], levels, version="v1", today=later
        )
        tide.build(con, stations, lambda: gauges, residuals, levels, version="v1", today=later)
        assert con.execute("SELECT DISTINCT method FROM lake.tide_levels").fetchall() == [
            ("observed",)
        ]


def spilled_crossings(tmp_path, wrap):
    """`crossings` over 3M medians, with DuckDB at 64 MB and its spill capped at 16 MB."""
    con = duckdb.connect()
    con.execute("SET memory_limit = '64MB'")
    con.execute(f"SET temp_directory = '{tmp_path}'")
    con.execute("SET max_temp_directory_size = '16MB'")
    con.execute("SET threads = 1")

    def work(con):
        # 40 vessels of 100 files each, over 512² pixels in 8 tiles: about 11 vessels a pixel.
        con.execute(
            """CREATE TABLE cal_obs AS SELECT (i % 8)::INTEGER AS tile_id,
              ((i // 512) % 512)::INTEGER AS py, (i % 512)::INTEGER AS px,
              'v' || (i % 40) AS vessel, (i % 4000)::BIGINT AS file_id,
              TIMESTAMP '2026-01-01' AS t, (random() * 30)::FLOAT AS m,
              TIMESTAMP '2026-01-01' AS t_last, false AS lost
            FROM range(3000000) r(i)"""
        )
        con.execute(
            """CREATE TABLE file_units AS SELECT DISTINCT vessel, file_id,
              (file_id % 40)::INTEGER AS unit FROM cal_obs"""
        )
        calibrate.crossings(con)
        return con.execute("SELECT count(*) FROM xrows").fetchone()[0]

    return wrap(work)(con)


def test_calibrates_medians_past_memory_and_the_spill_cap(tmp_path):
    assert spilled_crossings(tmp_path, calibrate.on_disk) > 0
    assert not list(tmp_path.glob("calibrate-*"))
    # The same tables held in memory spill uncompressed, past the cap.
    with pytest.raises(duckdb.OutOfMemoryException):
        spilled_crossings(tmp_path, lambda fn: fn)


def test_working_tables_reuse_the_file_space_they_free(tmp_path):
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{tmp_path}'")
    path = tmp_path / f"calibrate-{os.getpid()}.duckdb"
    sizes = []

    @calibrate.on_disk
    def work(con):
        for _ in range(10):
            con.execute(
                "CREATE OR REPLACE TABLE t AS SELECT random()::FLOAT AS m FROM range(2000000)"
            )
            calibrate.release()
            sizes.append(path.stat().st_size)

    work(con)
    # Two copies' blocks: the one replaced and the one replacing it. A few 256 KiB blocks
    # more come and go with DuckDB's metadata; a copy kept would be about 8 MB.
    assert sizes[-1] <= sizes[1] + 4 * 256 * 1024


def judged_past_limits(tmp_path, monkeypatch, tile_rows, file_rows):
    """The steps after `crossings`, each over every tile, with DuckDB at 64 MB and its spill
    capped at 16 MB, in runs of `tile_rows` medians and batches of `file_rows`."""
    monkeypatch.setattr(calibrate, "TILE_ROWS", tile_rows)
    monkeypatch.setattr(calibrate, "TRANSIT_ROWS", file_rows)
    tmp_path = tmp_path / str(tile_rows)
    tmp_path.mkdir()
    con = duckdb.connect()
    con.execute("SET memory_limit = '64MB'")
    con.execute(f"SET temp_directory = '{tmp_path}'")
    con.execute("SET max_temp_directory_size = '16MB'")
    con.execute("SET threads = 1")
    con.execute(f"ATTACH '{tmp_path / 'lake.duckdb'}' AS lake")
    con.execute(
        """CREATE TABLE lake.files AS SELECT i::BIGINT AS file_id, 'h' || i AS content_hash,
          'v' || (i % 40) AS vessel, TIMESTAMP '2026-01-01' AS time_min,
          TIMESTAMP '2026-01-02' AS time_max, 'active' AS status FROM range(4000) r(i)"""
    )
    # A survey at every pixel, flat and 10 m deep, which anchors.
    con.execute(
        """CREATE TABLE lake.reference_pixels AS SELECT (i % 64)::INTEGER AS tile_id,
          ((i // 256) % 256)::INTEGER AS py, (i % 256)::INTEGER AS px, 10.0::FLOAT AS depth,
          0.1::FLOAT AS relief, 0.5::FLOAT AS uncertainty, 's102' AS source
        FROM range(65536) r(i)"""
    )
    con.execute(
        "CREATE TABLE lake.points (cell_id INTEGER, tile_id INTEGER, unique_id VARCHAR, file_id BIGINT)"
    )

    @calibrate.on_disk
    def work(con):
        # 40 vessels of 100 files each, over 256² pixels in 64 tiles: about 11 vessels a
        # pixel, a third of their medians lost.
        con.execute(
            """CREATE TABLE cal_obs AS SELECT (i % 64)::INTEGER AS tile_id,
              ((i // 256) % 256)::INTEGER AS py, (i % 256)::INTEGER AS px,
              'v' || (i % 40) AS vessel, (i % 4000)::BIGINT AS file_id,
              TIMESTAMP '2026-01-01' AS t, (5 + random() * 10)::FLOAT AS m,
              TIMESTAMP '2026-01-01' AS t_last, i % 3 = 0 AS lost
            FROM range(750000) r(i)"""
        )
        names = calibrate.units_for(con, {})
        calibrate.reference_px(con)
        calibrate.crossings(con)
        n = len(names)
        offset, anchored = np.zeros(n), np.ones(n, bool)
        anchor, *_ = calibrate.anchors(con, n)
        transits = calibrate.transit_offsets(con, offset)
        calibrate.judge_lost(con, offset, anchored)
        calibrate.stuck_runs(con, offset, np.full(n, "anchored"))
        assert reference_mod.unsampled_tiles(con, "s102") == []
        # Last: it gives `file_units` a unit per segment.
        calibrate.without_lost_steps(con, {v: [datetime(2026, 1, 1)] for v, _ in names})
        return anchor, transits

    return work(con)


def test_judges_every_tile_past_memory_and_the_spill_cap(tmp_path, monkeypatch):
    anchor, transits = judged_past_limits(tmp_path, monkeypatch, 12_500, 50_000)
    assert not np.isnan(anchor).any()
    assert len(transits) == 4000
    # Every tile at once, `transit_offsets` runs out.
    with pytest.raises(duckdb.OutOfMemoryException):
        judged_past_limits(tmp_path, monkeypatch, 10**9, 10**9)


def rounded(rows):
    return [tuple(round(v, 9) if isinstance(v, float) else v for v in r) for r in rows]


def judged_by_tile_runs(tmp_path, tile_rows, file_rows):
    """Each step after `crossings`, over 64 tiles of medians and a survey of half of them,
    with runs of `tile_rows` medians and batches of `file_rows`. One vessel reads 1 m over
    the survey's 10 m, so it reads lost, and a month of it is set aside."""
    con = duckdb.connect()
    con.execute("SET threads = 1")
    con.execute(f"ATTACH '{tmp_path / f'lake-{tile_rows}.duckdb'}' AS lake")
    con.execute(
        """CREATE TABLE lake.files AS SELECT i::BIGINT AS file_id, 'h' || i AS content_hash,
          'v' || (i % 40) AS vessel, TIMESTAMP '2026-01-01' AS time_min,
          TIMESTAMP '2026-01-02' AS time_max, 'active' AS status FROM range(4000) r(i)"""
    )
    con.execute(
        """CREATE TABLE lake.reference_pixels AS SELECT (i % 64)::INTEGER AS tile_id,
          ((i // 128) % 128)::INTEGER AS py, (i % 128)::INTEGER AS px, 10.0::FLOAT AS depth,
          0.1::FLOAT AS relief, 0.5::FLOAT AS uncertainty, 's102' AS source
        FROM range(16384) r(i) WHERE i % 64 < 32"""
    )
    con.execute(
        "CREATE TABLE lake.points (cell_id INTEGER, tile_id INTEGER, unique_id VARCHAR, file_id BIGINT)"
    )

    @calibrate.on_disk
    def work(con):
        con.execute(
            """CREATE TABLE cal_obs AS SELECT (i % 64)::INTEGER AS tile_id,
              ((i // 128) % 128)::INTEGER AS py, (i % 128)::INTEGER AS px,
              'v' || (i % 40) AS vessel, (i % 4000)::BIGINT AS file_id,
              TIMESTAMP '2026-01-01' AS t,
              (CASE WHEN i % 40 = 0 THEN 1 ELSE 5 + hash(i) % 1000 / 100 END)::FLOAT AS m,
              TIMESTAMP '2026-01-01' AS t_last, i % 7 = 0 AS lost
            FROM range(60000) r(i)"""
        )
        names = calibrate.units_for(con, {})
        calibrate.reference_px(con)
        calibrate.crossings(con)
        n = len(names)
        offset, anchored = np.zeros(n), np.ones(n, bool)
        out = {
            "anchors": [a.tolist() for a in calibrate.anchors(con, n)],
            # Rounded: a run's sums add in another order, which moves the last bits.
            "transits": rounded(calibrate.transit_offsets(con, offset)),
            "all transits": rounded(calibrate.transit_offsets(con, offset, lost=True)),
            "lost": calibrate.judge_lost(con, offset, anchored),
            "runs": sorted(calibrate.stuck_runs(con, offset, np.full(n, "anchored"))),
            "months": con.execute("SELECT * FROM vessel_months ORDER BY ALL").fetchall(),
            "unsampled": reference_mod.unsampled_tiles(con, "s102"),
            "reset": calibrate.reset_lost(con, ["v1", "v2"])
            or con.execute("SELECT count(*) FROM cal_obs WHERE lost").fetchone()[0],
            "steps": calibrate.without_lost_steps(
                con, {v: [datetime(2026, 1, 1, 12)] for v, _ in names}
            ),
        }
        return out

    return work(con)


@pytest.mark.parametrize("run_points, fails", [(50_000, False), (10**9, True)])
def test_finds_changed_runs_tiles_past_memory_and_the_spill_cap(
    tmp_path, monkeypatch, run_points, fails
):
    # Every sounding under a changed run on a first calibrate, at 64 MB with the spill capped
    # at 16 MB: the join over every tile at once fails.
    monkeypatch.setattr(calibrate, "RUN_POINTS", run_points)
    con = duckdb.connect()
    con.execute("SET memory_limit = '64MB'")
    con.execute(f"SET temp_directory = '{tmp_path}'")
    con.execute("SET max_temp_directory_size = '16MB'")
    con.execute("SET threads = 1")
    con.execute(f"ATTACH '{tmp_path / 'lake.duckdb'}' AS lake")
    # 3M soundings of 400 files over 64 tiles, a second apart, and a run in each file's tiles.
    con.execute(
        """CREATE TABLE lake.points AS SELECT (i % 400)::BIGINT AS file_id,
          (i // 400 % 64)::INTEGER AS tile_id, TIMESTAMP '2026-01-01' + to_seconds(i) AS time
        FROM range(3000000) r(i)"""
    )
    con.execute(
        """CREATE TABLE lake.files AS SELECT i::BIGINT AS file_id, 'h' || i AS content_hash
        FROM range(400) r(i)"""
    )
    con.execute(
        """CREATE TABLE lake.lost_runs AS SELECT 'h' || (i % 400) AS content_hash, 'v' AS vessel,
          (i // 400)::INTEGER AS tile_id, TIMESTAMP '2026-01-01' AS t_start,
          TIMESTAMP '2026-02-01' AS t_end
        FROM range(400 * 64) r(i)"""
    )
    con.execute("CREATE TEMP TABLE old_runs AS FROM lake.lost_runs LIMIT 0")
    if fails:
        with pytest.raises(duckdb.OutOfMemoryException):
            calibrate.changed_run_tiles(con)
    else:
        calibrate.changed_run_tiles(con)
        assert con.execute("SELECT count(*) FROM run_tiles").fetchone()[0] == 64


# A tile a run and a file a batch; and runs of several tiles, splitting files' rows.
@pytest.mark.parametrize("tile_rows, file_rows", [(1, 1), (4_000, 30)])
def test_a_run_of_tiles_at_a_time_gives_what_every_tile_at_once_does(
    tmp_path, monkeypatch, tile_rows, file_rows
):
    monkeypatch.setattr(calibrate, "TILE_ROWS", tile_rows)
    monkeypatch.setattr(calibrate, "TRANSIT_ROWS", file_rows)
    monkeypatch.setattr(reference_mod, "PREFETCH_PIXELS", tile_rows)
    batched = judged_by_tile_runs(tmp_path, tile_rows, file_rows)
    monkeypatch.setattr(calibrate, "TILE_ROWS", 10**9)
    monkeypatch.setattr(calibrate, "TRANSIT_ROWS", 10**9)
    monkeypatch.setattr(reference_mod, "PREFETCH_PIXELS", 10**9)
    whole = judged_by_tile_runs(tmp_path, 10**9, 10**9)
    assert batched == whole
    # Something to compare: a month set aside, lost medians, unsurveyed tiles.
    assert whole["runs"] and whole["lost"] and whole["unsampled"] == list(range(32, 64))


def test_ranges_split_runs_of_keys_by_their_rows():
    assert ranges([], 10) == []
    assert ranges([(1, 4), (2, 6), (5, 1)], 10) == [(1, 2), (5, 5)]
    # A key past the limit is a run of its own.
    assert ranges([(1, 4), (2, 30), (3, 4)], 10) == [(1, 1), (2, 2), (3, 3)]


def test_a_calibrate_that_fails_keeps_what_it_reduced_and_sampled(env, tmp_path, monkeypatch):  # noqa: F811
    # Kept at once, not at the next checkpoint 15 minutes on: the planet's last 6.7M pixels
    # were sampled again by every run that failed in the solve.
    for n, rows, vessel in FLEET:
        put(env, n, rows, vessel)
    env.run("noaa")
    monkeypatch.setattr("grid.reference.coops_separation", lambda: lambda lon, lat: 0.0)
    with open_store(env.store) as con:
        untided(con)

    def fail(*args):
        raise RuntimeError("the solve failed")

    monkeypatch.setattr(calibrate, "solve_without_lost", fail)
    with pytest.raises(RuntimeError, match="solve failed"), open_store(env.store) as con:
        calibrate.run(con, [reference(tmp_path / "ref.tif", (0, 110))])
    assert env.query("SELECT count(*) > 0 FROM lake.file_medians") == [(True,)]
    assert env.query("SELECT count(depth) > 0 FROM lake.reference_pixels") == [(True,)]


def test_the_working_tables_move_changes_no_fingerprint():
    # Hashed as TEMP tables, as they were: a CREATE that `as_hashed` can't restore would
    # reduce every store's files again and leave its stuck runs stale.
    hashed = [
        calibrate.DEPENDENTS,
        *calibrate.SEARCH,
        inspect.getsource(calibrate.reference_px),
        inspect.getsource(calibrate.stuck_runs),
    ]
    for text in map(calibrate.as_hashed, hashed):
        assert "CREATE TABLE" not in text
        assert "CREATE OR REPLACE TABLE" not in text
