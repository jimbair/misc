#!/usr/bin/env python3
"""Cache NWS observations for a station (default KSAT) into SQLite.

  <script> fetch            # run from cron; idempotent
  <script> show [-n 24]     # latest N rows
  <script> show --since 2026-09-28
  <script> csv > out.csv
  <script>                  # == summary (per-day + range totals)
  <script> summary --table  # classic min/avg/max metrics table

Stdlib only. Source: https://api.weather.gov/stations/<ID>/observations
(the JSON behind the obhistory page). The API keeps about a week of
observations and serves them newest first, up to 500 per page; fetch
follows the pages back until it reaches what is already stored.

The API mixes three kinds of observation, told apart at ingest (kind_of):
the routine hourly METARs, SPECIs between them, and the station's 5-minute
observations, which carry no METAR text and no precipitation. Rain comes
from the METARs: each routine report's hourly amount, hours whose report is
missing recovered from the 3- and 6-hour totals, and the in-progress hour
from the latest SPECI.

Storage is canonical UTC, keyed by (station, ts); everything displayed
(show, summary, csv, day totals) is in the viewer's local time, and
--since/--until are interpreted as local wall time unless given with an
explicit UTC offset (e.g. 2026-09-28T12:00:00Z).
"""
import argparse
import csv
import datetime
import json
import os
import re
import sqlite3
import sys
import urllib.request

STATION = os.environ.get("KSAT_STATION", "KSAT")
DB = os.environ.get("KSAT_DB", os.path.expanduser("~/ksat_obs.db"))
# NWS asks for an identifying User-Agent; put a real contact here.
UA = os.environ.get("KSAT_UA", "ksat-obs-cache (you@example.com)")
URL = "https://api.weather.gov/stations/%s/observations"
# Most pages one fetch follows. The API keeps about a week (two pages for
# KSAT), so this only stops a runaway pagination loop.
MAX_PAGES = 10

# Minute of the routine hourly METAR (KSAT reports at :51). The minute is
# unchanged by the UTC normalization: US offsets are whole hours.
ROUTINE_MIN = int(os.environ.get("KSAT_ROUTINE_MIN", "51"))

# Kinds of observation (the obs.kind column; see kind_of).
ROUTINE = "routine"   # hourly METAR: its precip is that hour's rain
SPECIAL = "special"   # SPECI: its precip is rain since the last routine report
FIVE_MIN = "5min"     # automated 5-minute observation: no METAR text or precip

# Bumped whenever the obs table changes shape; a database written for
# another version is refused rather than misread (see open_db).
SCHEMA_VERSION = 2

# Single source of truth for the obs table: column names and order.
# DDL and the INSERT statement are generated from this, so a
# schema change happens in exactly one place.
COLUMNS = ["station", "ts", "kind", "temp_f", "dewpoint_f", "rh_pct",
           "wind_mph", "gust_mph", "wind_dir_deg", "vis_mi", "pressure_inhg",
           "precip_1h_in", "precip_3h_in", "precip_6h_in",
           "conditions", "raw_message", "raw_json"]
COL_DEFS = {  # column declarations that aren't plain REAL
    "station": "TEXT NOT NULL",
    "ts": "TEXT NOT NULL",           # canonical UTC ISO8601, normalized at ingest
    "kind": "TEXT NOT NULL",         # ROUTINE, SPECIAL or FIVE_MIN
    "conditions": "TEXT",
    "raw_message": "TEXT",
    "raw_json": "TEXT",
}
NUMERIC = [c for c in COLUMNS if c not in COL_DEFS]
TS = COLUMNS.index("ts")
SCHEMA = ("CREATE TABLE IF NOT EXISTS obs (\n"
          + ",\n".join(f"  {c} {COL_DEFS.get(c, 'REAL')}" for c in COLUMNS)
          + ",\n  PRIMARY KEY (station, ts)\n);")
# Named-column INSERT + guarded upsert. If NWS ever re-issues a record at the
# same timestamp (a COR report, or a "Z" preliminary value later replaced), a
# re-fetch can pick up the new version: ON CONFLICT updates the row only
# when the stored raw_json differs from the new one (re-fetching an unchanged
# record touches nothing). Numeric fields are COALESCE-protected so a null
# can never wipe out a value already stored; the raw METAR text is only
# replaced by a non-empty one, and likewise a METAR-derived kind is never
# downgraded to FIVE_MIN (which means "no METAR information"). (Whether
# NWS actually revises records here is unconfirmed.)
INSERT_SQL = ("INSERT INTO obs (" + ", ".join(COLUMNS) + ") VALUES ("
              + ",".join("?" * len(COLUMNS)) + ") "
              "ON CONFLICT(station, ts) DO UPDATE SET"
              f" kind=CASE excluded.kind WHEN '{FIVE_MIN}' THEN obs.kind"
              " ELSE excluded.kind END,"
              + "".join(f" {c}=COALESCE(excluded.{c}, obs.{c})," for c in NUMERIC)
              + " conditions=excluded.conditions,"
              " raw_message=COALESCE(NULLIF(excluded.raw_message, ''), obs.raw_message),"
              " raw_json=excluded.raw_json"
              " WHERE excluded.raw_json IS NOT obs.raw_json")

# Columns shown by `show`/`csv` and the (shorter) header printed for them.
SHOW_COLS = ["ts", "temp_f", "dewpoint_f", "rh_pct", "wind_mph", "gust_mph",
             "vis_mi", "pressure_inhg", "precip_1h_in", "conditions"]
HDR = ["ts", "temp_f", "dewpt_f", "rh%", "wind", "gust", "vis", "inHg",
       "precip1h", "conditions"]
# What summary reads: the statistics' columns plus what rain() needs.
SUMMARY_COLS = ["ts", "kind", "temp_f", "dewpoint_f", "rh_pct", "wind_mph",
                "gust_mph", "vis_mi", "pressure_inhg", "precip_1h_in",
                "precip_3h_in", "precip_6h_in", "raw_message"]
# Per-day summary table header (by_local_day view).
DAY_HDR = ["date", "obs", "rain (in)", "temp low", "temp high", "temp avg",
           "dew avg", "RH avg", "wind max", "gust max"]


def log(msg, file=None):
    """Print msg with a local timestamp, to stdout unless `file` is given.
    (stdout is looked up per call, so redirecting it works.)"""
    ts = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{ts} {msg}", file=file or sys.stdout)


def parse_ts(s):
    """Parse an ISO8601 timestamp; .replace() keeps 'Z' working pre-3.11."""
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))


def norm_ts(s):
    """Store every timestamp as canonical UTC, so ordering, filtering and day
    grouping don't depend on the host timezone. NWS returns the timestamp
    with a UTC offset; if it's already UTC this is a no-op, otherwise it
    converts the station-local offset to UTC. US offsets are whole hours, so
    the report minute (e.g. :51) is preserved either way."""
    return parse_ts(s).astimezone(datetime.timezone.utc).isoformat()


def local_ts(s):
    """Render a stored UTC timestamp in the viewer's local time, keeping
    the offset so it stays parseable and unambiguous even when local == UTC."""
    return parse_ts(s).astimezone().isoformat(timespec="seconds")


def resolve_bound(s):
    """Interpret a --since/--until value as viewer-local wall time unless it
    carries an explicit UTC offset; return the comparable canonical-UTC ISO
    string. So '2026-09-28' means local midnight, converted to UTC for the
    WHERE clause."""
    try:
        dt = parse_ts(s)
    except ValueError:
        print(f"error: unrecognized date/time {s!r} "
              "(use a local date or ISO timestamp)", file=sys.stderr)
        sys.exit(2)
    if dt.tzinfo is None:
        dt = dt.astimezone()          # naive -> local wall time
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


def bounds(args):
    """(since, until) as canonical-UTC strings; None where not given."""
    return (resolve_bound(args.since) if args.since else None,
            resolve_bound(args.until) if args.until else None)


def shift(bound, delta):
    """A canonical-UTC bound moved by `delta` (None, i.e. open, stays None)."""
    if bound is None:
        return None
    return (parse_ts(bound) + delta).isoformat(timespec="seconds")


def in_range(ts, lo, hi):
    """True when canonical-UTC `ts` is in [lo, hi); None bounds are open."""
    return (lo is None or ts >= lo) and (hi is None or ts < hi)


def val(p, key):
    """Float value of an NWS property dict ({"value": ...}), or None when
    absent. Non-numeric values are treated as missing rather than crashing
    the whole batch."""
    v = (p.get(key) or {}).get("value")
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def c2f(c): return None if c is None else round(c * 9 / 5 + 32, 1)
def kmh2mph(k): return None if k is None else round(k * 0.621371, 1)
def m2mi(m): return None if m is None else round(m / 1609.344, 2)
def pa2inhg(pa): return None if pa is None else round(pa / 3386.389, 2)
def mm2in(mm): return None if mm is None else round(mm / 25.4, 2)


def coalesce(*vals):
    """First argument that is not None (None if all are)."""
    for v in vals:
        if v is not None:
            return v
    return None


WIND_RE = re.compile(r"\b(VRB|\d{3})(\d{2,3})(?:G(\d{2,3}))?KT\b")
def kt2mph(k): return round(int(k) * 1.150779, 1)


def metar_wind(raw):
    """(dir_deg, speed_mph, gust_mph) from a METAR string, or None when it
    has no wind group. The API sometimes returns wind fields as null
    (qualityControl "Z") even though the METAR contains them, so the raw
    message is the fallback. Calm wind (00000KT) has no meaningful
    direction, so dir is None."""
    m = WIND_RE.search(raw or "")
    if not m:
        return None
    d, sp, g = m.groups()
    if int(sp) == 0:
        return (None, 0.0, None)
    return (None if d == "VRB" else float(d), kt2mph(sp), kt2mph(g) if g else None)


def remarks(raw):
    """The tokens of a METAR's remarks section (everything after RMK)."""
    return (raw or "").partition(" RMK ")[2].split()


def kind_of(ts, p):
    """ROUTINE, SPECIAL or FIVE_MIN for an observation at canonical-UTC `ts`
    with API properties `p`. Routine reports are known by their minute; the
    API gives every METAR-derived record an hourly precip field (even the
    odd one that lacks its METAR text), and the 5-minute observations
    neither."""
    if int(ts[14:16]) == ROUTINE_MIN:
        return ROUTINE
    if p.get("rawMessage") or "precipitationLastHour" in p:
        return SPECIAL
    return FIVE_MIN


def row_from_feature(f, station):
    """One obs row per GeoJSON feature; None when the feature lacks a
    timestamp (nothing to key the row on)."""
    p = f.get("properties") or {}
    ts = p.get("timestamp")
    if not ts:
        return None
    ts = norm_ts(ts)
    wdir = val(p, "windDirection")
    wspd = kmh2mph(val(p, "windSpeed"))
    wgust = kmh2mph(val(p, "windGust"))
    # Backfill only the wind fields the API left null; a present API value
    # always wins. (Most rows have no gust, so the parse runs often, but it's
    # a cheap regex and the result is only used to fill nulls.)
    if wdir is None or wspd is None or wgust is None:
        mw = metar_wind(p.get("rawMessage"))
        if mw:
            wdir  = wdir  if wdir  is not None else mw[0]
            wspd  = wspd  if wspd  is not None else mw[1]
            wgust = wgust if wgust is not None else mw[2]
    rh = val(p, "relativeHumidity")
    return (
        station, ts, kind_of(ts, p),
        c2f(val(p, "temperature")), c2f(val(p, "dewpoint")),
        round(rh, 1) if rh is not None else None,
        wspd, wgust, wdir,
        m2mi(val(p, "visibility")), pa2inhg(val(p, "barometricPressure")),
        mm2in(val(p, "precipitationLastHour")),
        mm2in(val(p, "precipitationLast3Hours")),
        mm2in(val(p, "precipitationLast6Hours")),
        p.get("textDescription"), p.get("rawMessage"), json.dumps(p),
    )


def open_db(path):
    """Open (creating if needed) the database at `path`. One whose obs table
    was laid out by another version of this script is refused."""
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    version = db.execute("PRAGMA user_version").fetchone()[0]
    exists = db.execute("SELECT 1 FROM sqlite_master"
                        " WHERE type = 'table' AND name = 'obs'").fetchone()
    if exists and version != SCHEMA_VERSION:
        db.close()
        sys.exit(f"error: {path} has an incompatible table layout (version "
                 f"{version}, this script needs {SCHEMA_VERSION}); move it "
                 "aside and run 'fetch' to start a new one")
    db.executescript(SCHEMA)
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return db


def store(db, rows):
    """Insert rows (see row_from_feature). A row whose (station, ts) already
    exists is updated only if its raw_json changed (see INSERT_SQL).
    Returns (new, updated)."""
    n0 = db.execute("SELECT count(*) FROM obs").fetchone()[0]
    c0 = db.total_changes
    db.executemany(INSERT_SQL, rows)
    db.commit()
    new = db.execute("SELECT count(*) FROM obs").fetchone()[0] - n0
    return new, db.total_changes - c0 - new


def fetch(db):
    """Store the station's new observations. The API serves about a week,
    newest first and up to 500 per page, so follow its pages back in time
    until one reaches what earlier runs stored (or the pages run out).
    Nothing is stored unless every page needed arrives: with only the newer
    pages stored, the next run would stop at them and never fetch the rest."""
    newest = db.execute("SELECT max(ts) FROM obs WHERE station = ?",
                        (STATION,)).fetchone()[0]
    url = URL % STATION
    pages, rows = 0, []
    while url and pages < MAX_PAGES:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept": "application/geo+json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        pages += 1
        page = [row for row in (row_from_feature(f, STATION)
                                for f in data.get("features") or [])
                if row is not None]
        if not page:
            break
        rows += page
        if newest is not None and min(row[TS] for row in page) <= newest:
            break                       # reached what is already stored
        url = (data.get("pagination") or {}).get("next")
    if not rows:
        # A station observed for weeks should never return zero features;
        # treat it as a failure so cron (or you) notices an outage / shape change.
        log(f"{STATION}: fetch returned 0 observations "
            "(API outage or response-shape change?)", sys.stderr)
        sys.exit(1)
    new, updated = store(db, rows)
    log(f"{STATION}: {len(rows)} fetched from {pages} page(s), "
        f"{new} new, {updated} updated")


# Also add the in-progress (partial) hour to rain totals. NWS specials report
# precip "since the last regular METAR", so the newest special with a
# positive value after the newest routine report is the not-yet-completed
# hour's amount (a lower bound; the label shows its as-of time). A trailing
# blank special (a missing value) is skipped in favor of the most recent
# meaningful one. Anchored to the newest routine report regardless of its
# precip, so a special inside an hour a routine already covers is never
# added (that would double-count). Per-day rows stay full-hours-only; the
# overall total picks this up, labeled. Set False to sum complete hours only.
INCLUDE_PARTIAL_HOUR = True

# Kinds of observation that count toward highs, lows and peak wind/gust;
# averages always use the routine reports only. The 5-minute observations
# catch peaks between hourly reports, but their temperatures are whole
# degrees C.
EXTREME_KINDS = (ROUTINE, SPECIAL, FIVE_MIN)

# A 3/6-hour precip total covers the hours before the report carrying it,
# so rain over a range also reads this far past both of its ends.
RAIN_MARGIN = datetime.timedelta(hours=6)

# METAR precipitation remarks: the hourly amount (Prrrr) and the 3/6-hour
# amount (6RRRR), in hundredths of an inch; //// when rain fell but could
# not be measured.
HOUR_GROUP = re.compile(r"P(\d{4}|////)")
SPAN_GROUP = re.compile(r"6(\d{4}|////)")


def span_hours(ts):
    """6 or 3 when the routine report at `ts` is the one sent for a 6-hourly
    (00/06/12/18 UTC) or 3-hourly (03/09/15/21 UTC) synoptic time, which
    carries the 6RRRR group; None for the other hours."""
    hour = (parse_ts(ts) + datetime.timedelta(minutes=30)).hour  # nearest hour
    return 6 if hour % 6 == 0 else 3 if hour % 3 == 0 else None


def remark_amount(raw, group):
    """Inches that the `group` remark of METAR text `raw` reports. 0.0 when
    the group is left out while the rain gauge works, which is how a METAR
    says no rain fell; None when that cannot be known: no METAR text or no
    remarks, the gauge out of service (PNO), or an amount of ////."""
    rmk = remarks(raw)
    if not rmk or "PNO" in rmk:
        return None
    for token in rmk:
        m = group.fullmatch(token)
        if m:
            return None if m.group(1) == "////" else int(m.group(1)) / 100
    return 0.0


def hour_rain(r):
    """Inches of rain report `r` gives for its hour (all of it for a routine
    report, the part so far for a special), or None when unknown. The API's
    figure comes first; the METAR text covers for it when it is null."""
    return coalesce(r["precip_1h_in"], remark_amount(r["raw_message"], HOUR_GROUP))


def span_rain(r):
    """(hours, inches) of the 3/6-hour total that routine report `r` carries,
    or None when it carries none or the total cannot be known."""
    hours = span_hours(r["ts"])
    if hours is None:
        return None
    total = coalesce(r["precip_6h_in"] if hours == 6 else r["precip_3h_in"],
                     remark_amount(r["raw_message"], SPAN_GROUP))
    return None if total is None else (hours, total)


def hourly_rain(rows):
    """{report ts: (inches, how)} for every hour from the first routine
    report in `rows` (one station) to the last.

    how is "report" (the hour's own report), "estimate" (no usable report;
    recovered from a 3/6-hour total) or "missing" (inches 0.0: nothing to
    recover it from). A total minus the known hours it covers is what fell
    in its unknown ones, split evenly among them (exact when there is only
    one). The 3-hour totals go first: they nest inside the 6-hour ones."""
    routine = {r["ts"]: r for r in rows if r["kind"] == ROUTINE}
    if not routine:
        return {}
    first, last = min(routine), max(routine)
    hours, t = {}, parse_ts(first)
    while t.isoformat() <= last:          # routine reports sit an hour apart
        r = routine.get(t.isoformat())
        v = hour_rain(r) if r else None
        hours[t.isoformat()] = (v, "missing" if v is None else "report")
        t += datetime.timedelta(hours=1)
    for span in (3, 6):
        for ts in sorted(routine):
            total = span_rain(routine[ts])
            if total is None or total[0] != span:
                continue
            end = parse_ts(ts)
            window = [(end - datetime.timedelta(hours=k)).isoformat()
                      for k in range(span)]
            if any(w not in hours for w in window):
                continue                  # reaches back before the data
            unknown = [w for w in window if hours[w][1] == "missing"]
            if not unknown:
                continue
            known = sum(hours[w][0] for w in window if hours[w][1] != "missing")
            share = max(0.0, total[1] - known) / len(unknown)
            for w in unknown:
                hours[w] = (share, "estimate")
    return {ts: (v or 0.0, how) for ts, (v, how) in hours.items()}


def rain(rows, lo=None, hi=None, include_partial=INCLUDE_PARTIAL_HOUR):
    """Rain over [lo, hi) (canonical UTC; None is open) from `rows` of one
    station, which should reach RAIN_MARGIN past both ends so 3/6-hour
    totals reported just outside the range still recover hours inside it.

    Returns a dict:
      hours    {report ts: (inches, how)} for the range's hours (hourly_rain)
      total    their sum plus the partial hour, rounded to 0.01 in
      wet      hours with rain (reported or recovered) plus the partial one
      peak     (inches, ts) of the wettest reported hour, or (None, None);
               recovered and partial hours are left out as estimates
      partial  (inches, ts) of the in-progress hour, or (0.0, None)
    """
    hours = {ts: v for ts, v in hourly_rain(rows).items()
             if in_range(ts, lo, hi)}
    partial = (0.0, None)
    if include_partial:
        inside = [r for r in rows if in_range(r["ts"], lo, hi)]
        latest = max((r["ts"] for r in inside if r["kind"] == ROUTINE),
                     default="")
        # With no routine report in range, the newest special with rain
        # stands in for the partial hour (an upper bound on it).
        amounts = [(hour_rain(r), r["ts"]) for r in inside
                   if r["kind"] == SPECIAL and r["ts"] > latest]
        wet = [a for a in amounts if a[0]]
        if wet:
            partial = max(wet, key=lambda a: a[1])   # the newest
    reported = [(v, ts) for ts, (v, how) in hours.items() if how == "report"]
    return {
        "hours": hours,
        "total": round(sum(v for v, _ in hours.values()) + partial[0], 2),
        "wet": (sum(1 for v, _ in hours.values() if v > 0)
                + (1 if partial[0] > 0 else 0)),
        "peak": max(reported) if reported else (None, None),
        "partial": partial,
    }


def rain_notes(rn):
    """Lines saying what a rain total holds besides reported hours."""
    estimated = sum(v for v, how in rn["hours"].values() if how == "estimate")
    notes = []
    if estimated >= 0.005:
        notes.append(f"includes {estimated:.2f} in estimated from 3/6-hour totals")
    amount, as_of = rn["partial"]
    if amount:
        notes.append(f"includes the in-progress hour: +{amount:.2f} in, "
                     f"as of {local_ts(as_of)}")
    return notes


def where_clause(lo, hi):
    """WHERE fragment selecting this station's rows in [lo, hi): canonical-
    UTC bounds (see bounds()) compared lexicographically against the stored
    canonical-UTC ts; --since inclusive, --until exclusive, so --since A
    --until B covers local days A .. B-1."""
    where, params = ["station = ?"], [STATION]
    if lo:
        where.append("ts >= ?"); params.append(lo)
    if hi:
        where.append("ts < ?"); params.append(hi)
    return " WHERE " + " AND ".join(where), params


def query(db, lo, hi, n):
    """Display rows, newest first, at most n. Ordering is on the stored UTC
    ts, which is chronological order regardless of local DST transitions."""
    w, params = where_clause(lo, hi)
    sql = ("SELECT " + ", ".join(SHOW_COLS) + " FROM obs" + w
           + " ORDER BY ts DESC LIMIT ?")
    return db.execute(sql, params + [n]).fetchall()


def render(hdr, rows, left=(0,)):
    """Print a table with each column as wide as its widest cell."""
    rows = [["" if v is None else str(v) for v in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(hdr)]
    def fmt(cells):
        return "  ".join(c.ljust(w) if i in left else c.rjust(w)
                         for i, (c, w) in enumerate(zip(cells, widths))).rstrip()
    print(fmt(hdr))
    for r in rows:
        print(fmt(r))


def stats(vals, nd=1):
    """(min, avg, max) of the non-None values; (None, None, None) if empty.
    The average is rounded to nd decimals; min/max keep their stored precision."""
    v = [x for x in vals if x is not None]
    return (min(v), round(sum(v) / len(v), nd), max(v)) if v else (None, None, None)


def summary(args, db):
    """Banner + either the per-day breakdown (default) or the classic
    min/avg/max metrics table (--table). A note about missing hourly rain
    reports is printed only when some are; it is a warning when not all of
    them could be recovered."""
    lo, hi = bounds(args)
    w, params = where_clause(shift(lo, -RAIN_MARGIN), shift(hi, RAIN_MARGIN))
    wide = db.execute("SELECT " + ", ".join(SUMMARY_COLS) + " FROM obs" + w
                      + " ORDER BY ts", params).fetchall()
    rows = [r for r in wide if in_range(r["ts"], lo, hi)]
    if not rows:
        print("no observations in that range"); return
    rn = rain(wide, lo, hi)
    print(f"{STATION}  {local_ts(rows[0]['ts'])} .. {local_ts(rows[-1]['ts'])}  (local)")
    hows = [how for _, how in rn["hours"].values()]
    recovered, lost = hows.count("estimate"), hows.count("missing")
    if recovered or lost:
        msg = f"{recovered + lost} of {len(hows)} hourly rain reports missing"
        if recovered:
            msg += f", {recovered} recovered from 3/6-hour totals"
        print(f"Warning: {msg} — rain total may be low" if lost else f"Note: {msg}")
    print()
    if args.table:
        summary_table(rows, rn)
    else:
        by_local_day(rows, rn)


def summary_table(rows, rn):
    """Classic min/avg/max metrics over the range (the pre-by-day view)."""
    routine = [r for r in rows if r["kind"] == ROUTINE]
    extreme = [r for r in rows if r["kind"] in EXTREME_KINDS]
    metrics = [  # (label, column, show min, show avg, show max, avg decimals)
        ("temp_f", "temp_f", True, True, True, 1),
        ("dewpt_f", "dewpoint_f", True, True, True, 1),
        ("rh%", "rh_pct", True, True, True, 1),
        ("wind_mph", "wind_mph", True, True, True, 1),
        ("gust_mph", "gust_mph", False, False, True, 1),
        ("vis_mi", "vis_mi", True, True, True, 2),
        ("inHg", "pressure_inhg", True, True, True, 2),
    ]
    table = []
    for label, col, show_min, show_avg, show_max, nd in metrics:
        lo, _, hi = stats([r[col] for r in extreme])     # extremes: EXTREME_KINDS
        _, avg, _ = stats([r[col] for r in routine], nd)  # averages: routine reports only
        table.append([label,
                      lo if show_min else "",
                      avg if show_avg else "",
                      hi if show_max else ""])
    render(["", "min", "avg", "max"], table, left=(0,))
    mx, mts = rn["peak"]
    print(f"\nRain: {rn['total']:.2f} in over {rn['wet']} wet hour(s)"
          + (f"; max {mx} in/h at {local_ts(mts)}" if mx else ""))
    for note in rain_notes(rn):
        print(f"({note})")
    print(f"min/max use {'/'.join(EXTREME_KINDS)} observations; "
          "averages use routine hourly reports only")


def by_local_day(rows, rn):
    """One row per viewer-local day, plus an 'overall' row carrying the
    range totals/averages. Per-day rain is complete hours only (reported or
    recovered, each on the day of its report); the overall row adds the
    in-progress partial hour when INCLUDE_PARTIAL_HOUR is set, labeled
    below. The heaviest single reported hour is printed below the table."""
    def day(ts):
        return parse_ts(ts).astimezone().date().isoformat()
    days = {}
    for r in rows:
        days.setdefault(day(r["ts"]), []).append(r)
    day_rain = {}
    for ts, (v, _) in rn["hours"].items():
        day_rain[day(ts)] = day_rain.get(day(ts), 0.0) + v

    def line(label, rs, rain_in):
        routine = [r for r in rs if r["kind"] == ROUTINE]
        extreme = [r for r in rs if r["kind"] in EXTREME_KINDS]
        tmin, _, tmax = stats([r["temp_f"] for r in extreme])
        return [label, len(rs), f"{rain_in:.2f}", tmin, tmax,
                stats([r["temp_f"] for r in routine])[1],
                stats([r["dewpoint_f"] for r in routine])[1],
                stats([r["rh_pct"] for r in routine])[1],
                stats([r["wind_mph"] for r in extreme])[2],
                stats([r["gust_mph"] for r in extreme])[2]]

    out = [line(d, rs, day_rain.get(d, 0.0)) for d, rs in days.items()]
    out.append([""] * len(DAY_HDR))                      # blank line before the overall row
    out.append(line("overall", rows, rn["total"]))
    render(DAY_HDR, out)
    notes = rain_notes(rn)
    if notes:
        print()
        for note in notes:
            print(f"Rain total {note}")
        if rn["partial"][0]:
            print("(per-day rows show complete hours only)")
    mx, mts = rn["peak"]
    if mx:
        print(f"\nHeaviest {mx} in/h at {local_ts(mts)}")


def build_parser():
    rng = argparse.ArgumentParser(add_help=False)  # range options shared by the read commands
    rng.add_argument("--since", metavar="TS",
                     help="inclusive lower bound, local date or timestamp")
    rng.add_argument("--until", metavar="TS",
                     help="exclusive upper bound, local date or timestamp")

    prog = os.path.basename(sys.argv[0])  # so --help examples always match the real name
    examples = [
        (f"{prog} fetch",                      "fetch + store new observations"),
        (f"{prog}",                            "per-day summary of everything stored"),
        (f"{prog} summary --since 2026-09-28", "per-day summary from Sept 28 onward"),
        (f"{prog} summary --table",            "classic min/avg/max metrics table"),
        (f"{prog} show -n 48",                 "48 most recent observations"),
        (f"{prog} show --since 2026-09-28",    "everything since Sept 28"),
        (f"{prog} csv --since 2026-09-28",     "CSV from Sept 28 (pipe to a file)"),
    ]
    width = max(len(cmd) for cmd, _ in examples) + 2
    epilog = ("examples:\n"
              + "\n".join("  " + cmd.ljust(width) + "# " + note
                          for cmd, note in examples))
    ap = argparse.ArgumentParser(
        description="Cache NWS station observations in SQLite",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=False)  # no subcommand -> default summary

    sub.add_parser("fetch", help="fetch and store new observations (idempotent)")
    s = sub.add_parser("show", parents=[rng],
                       help="print the latest N rows",
                       description="Print the most recent observations, newest first.",
                       epilog="examples:\n"
                              "  show                 # latest 24 rows\n"
                              "  show -n 48           # latest 48 rows\n"
                              "  show --since 2026-09-28   # everything since that date",
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("-n", type=int, default=24,
                   help="max rows to display, e.g. 'show -n 48' (applies with --since too)")
    sm = sub.add_parser("summary", parents=[rng],
                        help="per-day breakdown + range totals (default view)")
    sm.add_argument("--table", action="store_true",
                    help="classic min/avg/max metrics table instead")
    sub.add_parser("repair", help="fill missing wind from stored raw METAR text")
    c = sub.add_parser("csv", parents=[rng], help="dump rows as CSV")
    c.add_argument("-n", type=int, default=10**9, help="max rows, e.g. 'csv -n 48'")
    return ap


def do_fetch(args, db):
    try:
        fetch(db)
    except SystemExit:
        raise
    except Exception as e:
        log(f"{STATION}: fetch failed: {e}", sys.stderr)
        sys.exit(1)


def do_repair(args, db):
    """Backfill wind fields left null at ingest (quality-control "Z" rows, or
    rows stored before per-field backfill existed). Fills only null fields;
    never overwrites a value that's already present. Counts only rows that
    actually changed, so a re-run with nothing left to fill reports 0."""
    fixed = 0
    rows = db.execute(
        "SELECT ts, wind_dir_deg, wind_mph, gust_mph, raw_message FROM obs"
        " WHERE station = ?"
        "   AND (wind_dir_deg IS NULL OR wind_mph IS NULL OR gust_mph IS NULL)"
        "   AND raw_message IS NOT NULL", (STATION,)).fetchall()
    for ts, d, sp, g, raw in rows:
        mw = metar_wind(raw)
        if not mw:
            continue
        nd, ns, ng = coalesce(d, mw[0]), coalesce(sp, mw[1]), coalesce(g, mw[2])
        if (nd, ns, ng) != (d, sp, g):
            db.execute("UPDATE obs SET wind_dir_deg=?, wind_mph=?, gust_mph=?"
                       " WHERE station=? AND ts=?", (nd, ns, ng, STATION, ts))
            fixed += 1
    db.commit()
    log(f"{STATION}: repaired wind on {fixed} rows")


def do_show(args, db):
    lo, hi = bounds(args)
    rows = [(local_ts(r[0]), *r[1:]) for r in query(db, lo, hi, args.n)]
    render(HDR, rows, left=(0, len(HDR) - 1))
    w, params = where_clause(lo, hi)
    total, first, last = db.execute(
        "SELECT count(*), min(ts), max(ts) FROM obs" + w, params).fetchone()
    if total:
        print(f"\n{len(rows)} of {total} rows in range; covers "
              f"{local_ts(first)} .. {local_ts(last)} (local)")
    else:
        print("\nno rows in that range")


def do_csv(args, db):
    out = csv.writer(sys.stdout)
    out.writerow(HDR)
    out.writerows((local_ts(r[0]), *r[1:]) for r in query(db, *bounds(args), args.n))


def main():
    ap = build_parser()
    args = ap.parse_args()
    if args.cmd is None:            # no subcommand -> run the default summary
        args = ap.parse_args(["summary"])
    db = open_db(DB)
    try:
        {"fetch": do_fetch, "repair": do_repair, "show": do_show,
         "summary": summary, "csv": do_csv}[args.cmd](args, db)
    finally:
        db.close()


if __name__ == "__main__":
    main()
