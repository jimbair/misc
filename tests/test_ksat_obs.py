#!/usr/bin/env python3
"""Unit tests for ksat_obs.py"""

import argparse
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

# The script normally lives in ../python/ relative to this test file, but
# also support a copy/symlink placed alongside the tests.
_HERE = Path(__file__).resolve().parent
_SCRIPT_CANDIDATES = [
    _HERE / "ksat_obs.py",
    _HERE.parent / "python" / "ksat_obs.py",
]
SCRIPT_PATH = next((p for p in _SCRIPT_CANDIDATES if p.exists()), _SCRIPT_CANDIDATES[0])
spec = importlib.util.spec_from_file_location("ksat_obs", SCRIPT_PATH)
ksat_obs = importlib.util.module_from_spec(spec)
sys.modules["ksat_obs"] = ksat_obs
spec.loader.exec_module(ksat_obs)


def at(hhmm, day="08"):
    """Canonical-UTC timestamp on 2026-12-<day>."""
    return f"2026-12-{day}T{hhmm}:00+00:00"


def metar(ts, rmk=""):
    """METAR text the way the API returns it (no METAR/SPECI prefix)."""
    stamp = ts[8:10] + ts[11:13] + ts[14:16] + "Z"
    return f"KSAT {stamp} 01004KT 10SM CLR 07/04 A3023 RMK AO2 {rmk}".strip()


def feature(ts, raw=None, temp_c=None, p1=None, p3=None, p6=None, five_min=False):
    """A GeoJSON feature shaped like the API's (precip in mm). As in the
    real data, 5-minute observations have no METAR text and lack the
    hourly and 6-hour precip fields altogether."""
    p = {
        "timestamp": ts,
        "rawMessage": raw or "",
        "textDescription": "Clear",
        "temperature": {"unitCode": "wmoUnit:degC", "value": temp_c},
        "precipitationLast3Hours": {"unitCode": "wmoUnit:mm", "value": p3},
    }
    if not five_min:
        p["precipitationLastHour"] = {"unitCode": "wmoUnit:mm", "value": p1}
        p["precipitationLast6Hours"] = {"unitCode": "wmoUnit:mm", "value": p6}
    return {"properties": p}


def inches(x):
    """Millimetres the API would report for `x` inches."""
    return x * 25.4


class KsatTestCase(unittest.TestCase):
    """Pins the station and routine minute (both read from the environment
    at import) and provides an in-memory database."""

    def setUp(self):
        for name, value in (("STATION", "KSAT"), ("ROUTINE_MIN", 51)):
            patcher = patch.object(ksat_obs, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.db = ksat_obs.open_db(":memory:")
        self.addCleanup(self.db.close)

    def load(self, features, station="KSAT"):
        rows = [ksat_obs.row_from_feature(f, station) for f in features]
        return ksat_obs.store(self.db, [r for r in rows if r is not None])

    def count(self):
        return self.db.execute("SELECT count(*) FROM obs").fetchone()[0]

    def rain_rows(self):
        return self.db.execute(
            "SELECT " + ", ".join(ksat_obs.SUMMARY_COLS)
            + " FROM obs WHERE station = 'KSAT' ORDER BY ts").fetchall()

    def run_summary(self, since=None, until=None, table=False):
        out = io.StringIO()
        args = argparse.Namespace(since=since, until=until, table=table)
        with redirect_stdout(out):
            ksat_obs.summary(args, self.db)
        return out.getvalue()


# Real KSAT data, 2026-12-08: the 6-hourly report at 17:51Z carried 0.3 mm
# (0.01 in) over six hours whose hourly reports all showed nothing, and the
# 15:51Z report never reached the API.
DEC_8 = [
    feature(at("12:51"), raw=metar(at("12:51"))),
    feature(at("13:51"), raw=metar(at("13:51"), "P0000"), p1=0),
    feature(at("14:51"), raw=metar(at("14:51"))),
    feature(at("16:51"), p1=0),                       # no METAR text
    feature(at("17:51"), raw=metar(at("17:51"), "60001"), p6=0.3),
]


class TestKinds(KsatTestCase):

    def test_routine_reports_are_known_by_their_minute(self):
        self.assertEqual(ksat_obs.kind_of(at("17:51"), {}), ksat_obs.ROUTINE)

    def test_metar_derived_records_between_them_are_specials(self):
        self.assertEqual(
            ksat_obs.kind_of(at("17:10"), {"rawMessage": metar(at("17:10"))}),
            ksat_obs.SPECIAL)
        # Even without METAR text, the API gives them an hourly precip field.
        self.assertEqual(
            ksat_obs.kind_of(at("17:10"), {"rawMessage": "",
                                           "precipitationLastHour": {"value": None}}),
            ksat_obs.SPECIAL)

    def test_everything_else_is_a_five_minute_observation(self):
        self.assertEqual(ksat_obs.kind_of(at("17:10"), {"rawMessage": ""}),
                         ksat_obs.FIVE_MIN)


class TestStorage(KsatTestCase):

    def test_stations_sharing_a_timestamp_are_kept_apart(self):
        # The old table was keyed on ts alone: the second station's row was
        # silently dropped, and reads mixed the stations' other rows.
        self.load([feature(at("17:51"), raw=metar(at("17:51")), temp_c=20)])
        self.load([feature(at("17:51"), raw=metar(at("17:51")), temp_c=10)], "KAUS")
        self.assertEqual(self.count(), 2)
        rows = ksat_obs.query(self.db, None, None, 10)
        self.assertEqual([r["temp_f"] for r in rows], [68.0])

    def test_refetching_unchanged_records_touches_nothing(self):
        self.assertEqual(self.load(DEC_8), (5, 0))
        self.assertEqual(self.load(DEC_8), (0, 0))

    def test_revised_record_updates_without_wiping_stored_values(self):
        self.load([feature(at("17:51"), raw=metar(at("17:51")), temp_c=20)])
        revised = feature(at("17:51"), raw=metar(at("17:51")), temp_c=None)
        revised["properties"]["textDescription"] = "Mostly Clear"
        self.assertEqual(self.load([revised]), (0, 1))
        row = self.db.execute("SELECT temp_f, conditions FROM obs").fetchone()
        self.assertEqual(tuple(row), (68.0, "Mostly Clear"))

    def test_revision_without_metar_fields_keeps_the_kind(self):
        # Like the precip it keeps, a special must not turn into a 5-minute
        # observation because a revised record lost its METAR fields.
        self.load([feature(at("17:10"), raw=metar(at("17:10"), "P0004"),
                           p1=inches(0.04))])
        self.load([feature(at("17:10"), temp_c=20, five_min=True)])
        row = self.db.execute("SELECT kind, precip_1h_in FROM obs").fetchone()
        self.assertEqual(tuple(row), (ksat_obs.SPECIAL, 0.04))

    def test_database_with_the_old_layout_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            old = sqlite3.connect(path)
            old.execute("CREATE TABLE obs (ts TEXT PRIMARY KEY, station TEXT NOT NULL)")
            old.commit()
            old.close()
            with self.assertRaises(SystemExit) as caught:
                ksat_obs.open_db(path)
        self.assertIn("move it aside", caught.exception.code)

    def test_repair_touches_only_this_station(self):
        windy = metar(at("17:51")).replace("01004KT", "27015KT")
        self.load([feature(at("17:51"), raw=windy)])
        self.load([feature(at("17:51"), raw=windy)], "KAUS")
        # As if stored before ingest backfilled wind from the METAR text.
        self.db.execute("UPDATE obs SET wind_mph = NULL, wind_dir_deg = NULL")
        self.db.commit()
        with redirect_stdout(io.StringIO()):
            ksat_obs.do_repair(None, self.db)
        winds = dict(tuple(r) for r in self.db.execute("SELECT station, wind_mph FROM obs"))
        self.assertEqual(winds, {"KSAT": 17.3, "KAUS": None})


class FakeAPI:
    """Stand-in for urlopen: serves `pages` of features, then empty pages.
    Every page links to a next one, so only an empty page or MAX_PAGES ends
    the paging. Page number `fail_at` raises instead. Records every URL
    requested."""

    def __init__(self, pages, fail_at=None):
        self.pages = pages
        self.fail_at = fail_at
        self.urls = []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        index = int(req.full_url.split("cursor=")[1]) if "cursor=" in req.full_url else 0
        if index == self.fail_at:
            raise OSError("connection reset")
        body = {
            "features": self.pages[index] if index < len(self.pages) else [],
            "pagination": {"next": f"{ksat_obs.URL % 'KSAT'}?cursor={index + 1}"},
        }
        return io.BytesIO(json.dumps(body).encode())


class TestFetch(KsatTestCase):

    NEWER = [feature(at(t), raw=metar(at(t))) for t in ("17:51", "16:51")]
    OLDER = [feature(at(t), raw=metar(at(t))) for t in ("15:51", "14:51")]

    def fetch(self, api):
        with patch.object(ksat_obs.urllib.request, "urlopen", api), \
             redirect_stdout(io.StringIO()):
            ksat_obs.fetch(self.db)

    def test_empty_database_follows_every_page(self):
        # The old fetch read only the first page: 500 of KSAT's ~840 rows.
        api = FakeAPI([self.NEWER, self.OLDER])
        self.fetch(api)
        self.assertEqual(len(api.urls), 3)  # two pages, then an empty one
        self.assertEqual(self.count(), 4)

    def test_stops_once_a_page_reaches_stored_rows(self):
        self.load(self.OLDER)
        api = FakeAPI([self.NEWER + self.OLDER[:1], self.OLDER])
        self.fetch(api)
        self.assertEqual(len(api.urls), 1)
        self.assertEqual(self.count(), 4)

    def test_a_failed_page_stores_nothing_so_the_next_run_gets_it_all(self):
        with self.assertRaises(OSError):
            self.fetch(FakeAPI([self.NEWER, self.OLDER], fail_at=1))
        self.assertEqual(self.count(), 0)
        self.fetch(FakeAPI([self.NEWER, self.OLDER]))
        self.assertEqual(self.count(), 4)

    def test_a_pagination_loop_is_cut_off(self):
        api = FakeAPI([self.NEWER] * 50)
        self.fetch(api)
        self.assertEqual(len(api.urls), ksat_obs.MAX_PAGES)

    def test_log_line_keeps_its_wording(self):
        out = io.StringIO()
        with patch.object(ksat_obs.urllib.request, "urlopen",
                          FakeAPI([self.NEWER, self.OLDER])), redirect_stdout(out):
            ksat_obs.fetch(self.db)
        self.assertRegex(out.getvalue(), r"^\S+ KSAT: 4 fetched, 4 new, 0 updated\n$")

    def test_no_observations_at_all_is_a_failure(self):
        with self.assertRaises(SystemExit) as caught, \
             patch.object(sys, "stderr", io.StringIO()):
            self.fetch(FakeAPI([]))
        self.assertEqual(caught.exception.code, 1)


class TestRain(KsatTestCase):

    def test_missing_hour_recovered_from_a_six_hour_total(self):
        self.load(DEC_8)
        rn = ksat_obs.rain(self.rain_rows())
        self.assertEqual(rn["hours"][at("15:51")], (0.01, "estimate"))
        self.assertEqual(rn["total"], 0.01)
        self.assertEqual(rn["peak"], (0.0, at("17:51")))  # estimates are not peaks

    def test_three_hour_totals_are_applied_before_six_hour_ones(self):
        self.load([
            feature(at("12:51"), raw=metar(at("12:51"), "P0005"), p1=inches(0.05)),
            # 13:51 missing: inside the 3-hour span ending 14:51
            feature(at("14:51"), raw=metar(at("14:51"), "P0002 60010"),
                    p1=inches(0.02), p3=inches(0.10)),
            feature(at("15:51"), raw=metar(at("15:51"), "P0003"), p1=inches(0.03)),
            # 16:51 missing: only the 6-hour span ending 17:51 covers it
            feature(at("17:51"), raw=metar(at("17:51"), "60030"), p6=inches(0.30)),
        ])
        hours = ksat_obs.rain(self.rain_rows())["hours"]
        self.assertAlmostEqual(hours[at("13:51")][0], 0.03)   # 0.10 - 0.05 - 0.02
        self.assertAlmostEqual(hours[at("16:51")][0], 0.17)   # 0.30 - 0.13 known
        self.assertEqual({how for _, how in hours.values()}, {"report", "estimate"})

    def test_amounts_the_api_left_null_are_read_from_the_metar(self):
        self.load([feature(at(t), raw=metar(at(t))) for t in ("12:51", "13:51", "14:51")]
                  + [feature(at("16:51"), raw=metar(at("16:51"), "P0007")),
                     feature(at("17:51"), raw=metar(at("17:51"), "P0003 60012"))])
        rn = ksat_obs.rain(self.rain_rows())
        self.assertEqual(rn["hours"][at("16:51")], (0.07, "report"))
        self.assertAlmostEqual(rn["hours"][at("15:51")][0], 0.02)  # 0.12 - 0.10
        self.assertEqual(rn["total"], 0.12)

    def test_several_missing_hours_share_a_total_evenly(self):
        self.load([
            feature(at("12:51"), raw=metar(at("12:51"))),
            feature(at("13:51"), raw=metar(at("13:51"))),
            feature(at("17:51"), raw=metar(at("17:51"), "60012"), p6=inches(0.12)),
        ])
        hours = ksat_obs.rain(self.rain_rows())["hours"]
        for hhmm in ("14:51", "15:51", "16:51"):
            self.assertAlmostEqual(hours[at(hhmm)][0], 0.04)

    def test_six_hourly_metar_without_the_group_means_no_rain(self):
        # Dry hours with a missing report are recovered as 0, so a dry week
        # does not raise the "rain total may be low" warning.
        self.load([f for f in DEC_8 if f["properties"]["timestamp"] != at("17:51")]
                  + [feature(at("17:51"), raw=metar(at("17:51")))])
        rn = ksat_obs.rain(self.rain_rows())
        self.assertEqual(rn["hours"][at("15:51")], (0.0, "estimate"))
        self.assertNotIn("reports missing", self.run_summary())

    def test_unknown_six_hour_total_recovers_nothing(self):
        for last in (
            feature(at("17:51"), raw=metar(at("17:51"), "6////")),  # amount unknown
            feature(at("17:51"), raw=metar(at("17:51"), "PNO")),    # gauge out
            feature(at("17:51")),                                    # no METAR text
        ):
            with self.subTest(raw=last["properties"]["rawMessage"]):
                self.db.execute("DELETE FROM obs")
                self.load(DEC_8[:-1] + [last])
                rn = ksat_obs.rain(self.rain_rows())
                self.assertEqual(rn["hours"][at("15:51")], (0.0, "missing"))
                self.assertIn("rain total may be low", self.run_summary())

    def test_total_reported_after_the_range_recovers_hours_inside_it(self):
        self.load(DEC_8)
        # summary() reads RAIN_MARGIN past --until, so the 17:51 total counts.
        out = self.run_summary(until="2026-12-08T16:00:00Z", table=True)
        self.assertIn("Rain: 0.01 in over 1 wet hour(s)", out)

    def test_partial_hour_comes_from_the_newest_special_only(self):
        self.load([
            feature(at("16:51"), raw=metar(at("16:51"), "P0010"), p1=inches(0.10)),
            feature(at("17:10"), raw=metar(at("17:10"), "P0002"), p1=inches(0.02)),
            feature(at("17:20"), raw=metar(at("17:20"), "P0004"), p1=inches(0.04)),
            feature(at("17:25"), temp_c=20, five_min=True),
            feature(at("17:30"), raw=metar(at("17:30"))),   # blank special
        ])
        rn = ksat_obs.rain(self.rain_rows())
        self.assertEqual(rn["partial"], (0.04, at("17:20")))
        self.assertEqual(rn["total"], 0.14)
        self.assertEqual(rn["wet"], 2)

    def test_special_inside_a_reported_hour_is_not_added(self):
        self.load([
            feature(at("16:20"), raw=metar(at("16:20"), "P0004"), p1=inches(0.04)),
            feature(at("16:51"), raw=metar(at("16:51"), "P0010"), p1=inches(0.10)),
        ])
        self.assertEqual(ksat_obs.rain(self.rain_rows())["total"], 0.10)


class TestSummary(KsatTestCase):

    def test_extremes_include_five_minute_observations(self):
        # The 5-minute peak sets the max; the average stays routine-only.
        self.load([
            feature(at("16:51"), raw=metar(at("16:51")), temp_c=20),
            feature(at("17:05"), temp_c=22, five_min=True),
            feature(at("17:51"), raw=metar(at("17:51")), temp_c=21),
        ])
        out = self.run_summary(table=True)
        temp = next(line for line in out.splitlines() if line.startswith("temp_f"))
        self.assertEqual(temp.split()[1:], ["68.0", "68.9", "71.6"])

    def test_rain_messages_keep_their_wording(self):
        self.load(DEC_8[:-1] + [
            feature(at("17:51"), raw=metar(at("17:51"), "6////")),  # 15:51 stays unknown
            feature(at("18:10"), raw=metar(at("18:10"), "P0004"), p1=inches(0.04)),
        ])
        by_day, table = self.run_summary(), self.run_summary(table=True)
        for out in (by_day, table):
            self.assertIn("\nWarning: 1 of 6 hourly reports missing"
                          " — rain total may be low\n", out)
        self.assertIn("\nRain total includes the in-progress hour: +0.04 in (as of ", by_day)
        self.assertIn("); per-day rows show full hours only\n", by_day)
        self.assertIn("\n(includes in-progress partial hour +0.04 in, as of ", table)
        self.assertTrue(table.endswith("\nmin/max use all observations;"
                                       " averages and rain use routine hourly reports only\n"))

    def test_estimated_rain_is_labeled(self):
        self.load(DEC_8)
        self.assertIn("\nRain total includes 0.01 in estimated from 3/6-hour totals\n",
                      self.run_summary())
        self.assertIn("\n(includes 0.01 in estimated from 3/6-hour totals)\n",
                      self.run_summary(table=True))

    def test_no_rows_in_range(self):
        self.load(DEC_8)
        self.assertEqual(self.run_summary(since="2027-01-01T00:00:00Z"),
                         "no observations in that range\n")


if __name__ == "__main__":
    unittest.main()
