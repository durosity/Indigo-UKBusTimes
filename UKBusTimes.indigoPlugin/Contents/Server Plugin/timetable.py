"""
UK Bus Times - GTFS timetable handling.

Downloads a BODS regional GTFS zip, and builds a small SQLite cache holding:
  * every stop in the region (for the stop picker), with a short summary of
    the lines that call there
  * full stop lists for only the trips that serve the stops in use
  * the calendar, for working out which trips run on a given day

The zip is read in place (no extraction). The cache is built into a temp file
and swapped in atomically, so readers never see a half-built database.
"""

import csv
import datetime
import io
import math
import os
import sqlite3
import time
import urllib.request
import zipfile
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
UTC = datetime.timezone.utc

GTFS_URL = "https://data.bus-data.dft.gov.uk/timetable/download/gtfs-file/{region}/"
USER_AGENT = "Indigo-UKBusTimes/1.0"
SCHEMA_VERSION = "1"


class BuildCancelled(Exception):
    pass


def gtfs_secs(value):
    """'25:10:00' -> seconds after the service day's reference point."""
    h, m, s = value.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def service_base_utc(day):
    """GTFS times count from 'noon minus 12h' local time, which differs from
    midnight on clock-change days. Returns that reference point in UTC."""
    noon = datetime.datetime(day.year, day.month, day.day, 12, tzinfo=TZ)
    return noon.astimezone(UTC) - datetime.timedelta(hours=12)


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _reader(zf, name):
    fh = zf.open(name)
    return csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline=""))


class Timetable:
    def __init__(self, folder, logger):
        self.folder = folder
        self.logger = logger
        os.makedirs(folder, exist_ok=True)
        self.calendar = {}
        self.calendar_dates = {}
        self.stop_ids_built = set()
        self.meta = {}
        self._active_cache = {}

    # ------------------------------------------------------------------ paths
    def zip_path(self, region):
        return os.path.join(self.folder, f"gtfs_{region}.zip")

    def db_path(self, region):
        return os.path.join(self.folder, f"timetable_{region}.db")

    # --------------------------------------------------------------- download
    def download(self, region, cancel):
        url = GTFS_URL.format(region=region)
        final = self.zip_path(region)
        tmp = final + ".part"
        self.logger.info(f"Downloading {region.replace('_', ' ')} timetable from BODS…")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        started = time.time()
        size = 0
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
            while True:
                if cancel():
                    raise BuildCancelled()
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                out.write(chunk)
                size += len(chunk)
        # Check it is a usable GTFS zip before replacing the previous one
        with zipfile.ZipFile(tmp) as zf:
            names = set(zf.namelist())
            for needed in ("stops.txt", "stop_times.txt", "trips.txt", "routes.txt"):
                if needed not in names:
                    raise ValueError(f"Downloaded file is missing {needed}")
        os.replace(tmp, final)
        self.logger.info(
            f"Timetable downloaded ({size / 1048576:.0f} MB in {time.time() - started:.0f}s)"
        )
        return final

    @staticmethod
    def feed_version(zip_path):
        try:
            with zipfile.ZipFile(zip_path) as zf:
                if "feed_info.txt" not in zf.namelist():
                    return ""
                for row in _reader(zf, "feed_info.txt"):
                    return row.get("feed_version", "") or ""
        except Exception:
            return ""
        return ""

    # ------------------------------------------------------------------ build
    def build(self, region, wanted_stops, cancel):
        """Build the SQLite cache from the downloaded zip.

        wanted_stops: set of stop_ids (ATCO codes) whose trips are kept in full.
        """
        started = time.time()
        zpath = self.zip_path(region)
        final = self.db_path(region)
        tmp = final + ".building"
        if os.path.exists(tmp):
            os.remove(tmp)

        conn = sqlite3.connect(tmp)
        conn.executescript(
            """
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE stops (stop_id TEXT PRIMARY KEY, code TEXT, name TEXT,
                lat REAL, lon REAL, platform TEXT, lines TEXT);
            CREATE TABLE agencies (agency_id TEXT PRIMARY KEY, noc TEXT, name TEXT);
            CREATE TABLE routes (route_id TEXT PRIMARY KEY, agency_id TEXT, short_name TEXT);
            CREATE TABLE trips (trip_id TEXT PRIMARY KEY, route_id TEXT, service_id TEXT,
                headsign TEXT, direction_id TEXT, block_id TEXT,
                first_dep INTEGER, last_arr INTEGER, last_seq INTEGER,
                origin_stop TEXT, dest_stop TEXT);
            CREATE TABLE stop_times (trip_id TEXT, seq INTEGER, stop_id TEXT,
                arr INTEGER, dep INTEGER, pickup INTEGER, dropoff INTEGER);
            CREATE TABLE calendar (service_id TEXT PRIMARY KEY, days TEXT,
                start_date TEXT, end_date TEXT);
            CREATE TABLE calendar_dates (service_id TEXT, date TEXT, type INTEGER);
            """
        )

        with zipfile.ZipFile(zpath) as zf:
            names = set(zf.namelist())

            # Agencies and routes (small)
            for row in _reader(zf, "agency.txt"):
                conn.execute(
                    "INSERT OR REPLACE INTO agencies VALUES (?,?,?)",
                    (row["agency_id"], (row.get("agency_noc") or "").upper(), row.get("agency_name", "")),
                )
            route_name = {}
            for row in _reader(zf, "routes.txt"):
                short = (row.get("route_short_name") or row.get("route_long_name") or "").strip()
                route_name[row["route_id"]] = short
                conn.execute(
                    "INSERT OR REPLACE INTO routes VALUES (?,?,?)",
                    (row["route_id"], row.get("agency_id", ""), short),
                )

            # Trips: keep everything in memory for the stop_times passes
            trip_info = {}
            for row in _reader(zf, "trips.txt"):
                trip_info[row["trip_id"]] = (
                    row["route_id"],
                    row["service_id"],
                    (row.get("trip_headsign") or "").strip(),
                    row.get("direction_id", ""),
                    row.get("block_id", ""),
                )
            if cancel():
                raise BuildCancelled()

            # Pass 1: line summary per stop, and which trips serve wanted stops
            stop_lines = defaultdict(set)
            stop_heads = defaultdict(Counter)
            relevant = set()
            with zf.open("stop_times.txt") as fh:
                r = csv.reader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline=""))
                hdr = next(r)
                i_trip, i_stop = hdr.index("trip_id"), hdr.index("stop_id")
                i_pick = hdr.index("pickup_type") if "pickup_type" in hdr else None
                for n, row in enumerate(r):
                    if n % 500000 == 0 and cancel():
                        raise BuildCancelled()
                    tid, sid = row[i_trip], row[i_stop]
                    ti = trip_info.get(tid)
                    if ti is None:
                        continue
                    if i_pick is None or row[i_pick] != "1":
                        stop_lines[sid].add(route_name.get(ti[0], ""))
                        if ti[2]:
                            stop_heads[sid][ti[2]] += 1
                    if sid in wanted_stops:
                        relevant.add(tid)

            # Stops (all of them, for the picker)
            batch = []
            for row in _reader(zf, "stops.txt"):
                if (row.get("location_type") or "0") not in ("0", ""):
                    continue
                sid = row["stop_id"]
                try:
                    lat, lon = float(row["stop_lat"]), float(row["stop_lon"])
                except (TypeError, ValueError):
                    continue
                lines = sorted((l for l in stop_lines.get(sid, ()) if l), key=_line_sort_key)
                summary = ", ".join(lines[:8]) + ("…" if len(lines) > 8 else "")
                heads = stop_heads.get(sid)
                if heads:
                    top = [h for h, _ in heads.most_common(2)]
                    summary += " → " + " / ".join(top)
                batch.append((sid, row.get("stop_code", ""), row.get("stop_name", ""),
                              lat, lon, row.get("platform_code", ""), summary))
            conn.executemany("INSERT OR REPLACE INTO stops VALUES (?,?,?,?,?,?,?)", batch)
            del stop_lines, stop_heads, batch

            # Pass 2: full stop lists for relevant trips
            per_trip = defaultdict(list)
            if relevant:
                with zf.open("stop_times.txt") as fh:
                    r = csv.reader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline=""))
                    hdr = next(r)
                    idx = {k: hdr.index(k) for k in hdr}
                    for n, row in enumerate(r):
                        if n % 500000 == 0 and cancel():
                            raise BuildCancelled()
                        tid = row[idx["trip_id"]]
                        if tid not in relevant:
                            continue
                        arr = row[idx["arrival_time"]] or row[idx["departure_time"]]
                        dep = row[idx["departure_time"]] or arr
                        if not arr:
                            continue  # untimed stop; GTFS from BODS times every stop
                        per_trip[tid].append((
                            tid,
                            int(row[idx["stop_sequence"]]),
                            row[idx["stop_id"]],
                            gtfs_secs(arr),
                            gtfs_secs(dep),
                            int(row[idx["pickup_type"]] or 0) if "pickup_type" in idx else 0,
                            int(row[idx["drop_off_type"]] or 0) if "drop_off_type" in idx else 0,
                        ))

            trip_rows, st_rows, services = [], [], set()
            for tid, rows in per_trip.items():
                rows.sort(key=lambda x: x[1])
                route_id, service_id, headsign, direction, block = trip_info[tid]
                services.add(service_id)
                trip_rows.append((tid, route_id, service_id, headsign, direction, block,
                                  rows[0][4], rows[-1][3], rows[-1][1], rows[0][2], rows[-1][2]))
                st_rows.extend(rows)
            conn.executemany("INSERT INTO trips VALUES (?,?,?,?,?,?,?,?,?,?,?)", trip_rows)
            conn.executemany("INSERT INTO stop_times VALUES (?,?,?,?,?,?,?)", st_rows)

            # Calendar (only the services we need)
            if "calendar.txt" in names:
                for row in _reader(zf, "calendar.txt"):
                    if row["service_id"] in services:
                        days = "".join(row[d] for d in ("monday", "tuesday", "wednesday", "thursday",
                                                         "friday", "saturday", "sunday"))
                        conn.execute("INSERT OR REPLACE INTO calendar VALUES (?,?,?,?)",
                                     (row["service_id"], days, row["start_date"], row["end_date"]))
            if "calendar_dates.txt" in names:
                conn.executemany(
                    "INSERT INTO calendar_dates VALUES (?,?,?)",
                    ((row["service_id"], row["date"], int(row["exception_type"]))
                     for row in _reader(zf, "calendar_dates.txt") if row["service_id"] in services),
                )

        # Bounding box of the relevant trips, used for the live feed request
        bbox = conn.execute(
            "SELECT MIN(s.lat), MIN(s.lon), MAX(s.lat), MAX(s.lon) FROM stop_times st "
            "JOIN stops s ON s.stop_id = st.stop_id"
        ).fetchone()

        meta = {
            "schema": SCHEMA_VERSION,
            "region": region,
            "feed_version": self.feed_version(zpath),
            "built_at": datetime.datetime.now(UTC).isoformat(timespec="seconds"),
            "stops_built": ",".join(sorted(wanted_stops)),
            "bbox": ",".join(str(v) for v in bbox) if bbox and bbox[0] is not None else "",
        }
        conn.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
        conn.executescript(
            """
            CREATE INDEX st_stop ON stop_times(stop_id, dep);
            CREATE INDEX st_trip ON stop_times(trip_id, seq);
            CREATE INDEX stops_name ON stops(name);
            CREATE INDEX cd_sid ON calendar_dates(service_id);
            """
        )
        conn.commit()
        conn.close()
        os.replace(tmp, final)
        self.logger.info(
            f"Timetable cache built: {len(trip_rows):,} trips for {len(wanted_stops)} stop(s) "
            f"in {time.time() - started:.0f}s"
        )

    # ------------------------------------------------------------------- load
    def connect(self, region):
        path = self.db_path(region)
        if not os.path.exists(path):
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def read_meta(self, region):
        conn = self.connect(region)
        if conn is None:
            return {}
        try:
            return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def load(self, conn):
        """Pull the calendar into memory; called whenever a new cache appears."""
        self.meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        self.stop_ids_built = set(filter(None, self.meta.get("stops_built", "").split(",")))
        self.calendar = {r["service_id"]: (r["days"], r["start_date"], r["end_date"])
                         for r in conn.execute("SELECT * FROM calendar")}
        self.calendar_dates = defaultdict(dict)
        for r in conn.execute("SELECT * FROM calendar_dates"):
            self.calendar_dates[r["service_id"]][r["date"]] = r["type"]
        self._active_cache = {}

    def bbox(self):
        raw = self.meta.get("bbox", "")
        if not raw:
            return None
        return tuple(float(v) for v in raw.split(","))  # min_lat, min_lon, max_lat, max_lon

    # ------------------------------------------------------------ calendar
    def is_active(self, service_id, day):
        key = (service_id, day)
        hit = self._active_cache.get(key)
        if hit is not None:
            return hit
        ds = day.strftime("%Y%m%d")
        exc = self.calendar_dates.get(service_id, {}).get(ds)
        if exc == 1:
            result = True
        elif exc == 2:
            result = False
        else:
            cal = self.calendar.get(service_id)
            result = bool(cal and cal[1] <= ds <= cal[2] and cal[0][day.weekday()] == "1")
        if len(self._active_cache) > 20000:
            self._active_cache.clear()
        self._active_cache[key] = result
        return result

    # -------------------------------------------------------------- queries
    def stop(self, conn, stop_ref):
        """Find a stop by ATCO code or SMS (NaPTAN) code."""
        ref = stop_ref.strip()
        row = conn.execute("SELECT * FROM stops WHERE stop_id = ? COLLATE NOCASE", (ref,)).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM stops WHERE code = ? COLLATE NOCASE", (ref,)).fetchone()
        return row

    def search_stops(self, conn, text, limit=60):
        like = f"%{text.strip()}%"
        return conn.execute(
            "SELECT * FROM stops WHERE (name LIKE ? OR stop_id LIKE ? OR code LIKE ?) "
            "AND lines != '' ORDER BY name LIMIT ?",
            (like, like, like, limit),
        ).fetchall()

    def stops_near(self, conn, lat, lon, radius_m=800, limit=40):
        dlat = radius_m / 111000.0
        dlon = radius_m / (111000.0 * max(0.2, math.cos(math.radians(lat))))
        rows = conn.execute(
            "SELECT * FROM stops WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND lines != ''",
            (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
        ).fetchall()
        scored = sorted(((haversine_m(lat, lon, r["lat"], r["lon"]), r) for r in rows), key=lambda x: x[0])
        return [(d, r) for d, r in scored if d <= radius_m][:limit]

    def departures(self, conn, stop_id, now, back_s, ahead_s, lines=None):
        """Scheduled departures at a stop between now-back_s and now+ahead_s.

        Returns dicts sorted by scheduled time. Covers yesterday's service day
        too, so trips timed after 24:00 are included.
        """
        out = []
        today = now.astimezone(TZ).date()
        for day in (today - datetime.timedelta(days=1), today, today + datetime.timedelta(days=1)):
            base = service_base_utc(day)
            lo = int((now - base).total_seconds()) - back_s
            hi = int((now - base).total_seconds()) + ahead_s
            if hi < 0 or lo > 48 * 3600:
                continue
            rows = conn.execute(
                "SELECT st.trip_id, st.seq, st.dep, st.pickup, t.service_id, t.headsign, "
                "t.last_seq, t.dest_stop, r.short_name, a.noc, a.name AS operator, ds.name AS dest_name "
                "FROM stop_times st JOIN trips t ON t.trip_id = st.trip_id "
                "JOIN routes r ON r.route_id = t.route_id "
                "LEFT JOIN agencies a ON a.agency_id = r.agency_id "
                "LEFT JOIN stops ds ON ds.stop_id = t.dest_stop "
                "WHERE st.stop_id = ? AND st.dep BETWEEN ? AND ?",
                (stop_id, lo, hi),
            ).fetchall()
            for r in rows:
                if r["pickup"] == 1 or r["seq"] == r["last_seq"]:
                    continue  # set-down only, or the trip ends here
                if lines and (r["short_name"] or "").upper() not in lines:
                    continue
                if not self.is_active(r["service_id"], day):
                    continue
                out.append({
                    "trip_id": r["trip_id"],
                    "service_date": day,
                    "seq": r["seq"],
                    "scheduled": base + datetime.timedelta(seconds=r["dep"]),
                    "line": r["short_name"] or "",
                    "destination": r["headsign"] or r["dest_name"] or "",
                    "operator": r["operator"] or "",
                    "noc": r["noc"] or "",
                })
        out.sort(key=lambda d: d["scheduled"])
        return out

    def last_departure(self, conn, stop_id, day, lines=None):
        """Latest departure at the stop on a given service day (or None)."""
        base = service_base_utc(day)
        rows = conn.execute(
            "SELECT st.dep, st.seq, st.pickup, t.service_id, t.last_seq, r.short_name "
            "FROM stop_times st JOIN trips t ON t.trip_id = st.trip_id "
            "JOIN routes r ON r.route_id = t.route_id "
            "WHERE st.stop_id = ? ORDER BY st.dep DESC",
            (stop_id,),
        )
        for r in rows:
            if r["pickup"] == 1 or r["seq"] == r["last_seq"]:
                continue
            if lines and (r["short_name"] or "").upper() not in lines:
                continue
            if self.is_active(r["service_id"], day):
                return base + datetime.timedelta(seconds=r["dep"]), r["short_name"]
        return None

    def trips_running(self, conn, now, margin_s=1800):
        """Relevant trips that could be on the road right now."""
        out = []
        today = now.astimezone(TZ).date()
        for day in (today - datetime.timedelta(days=1), today):
            base = service_base_utc(day)
            t = int((now - base).total_seconds())
            rows = conn.execute(
                "SELECT t.trip_id, t.service_id, t.first_dep, t.last_arr, t.origin_stop, t.dest_stop, "
                "t.direction_id, r.short_name, a.noc FROM trips t "
                "JOIN routes r ON r.route_id = t.route_id "
                "LEFT JOIN agencies a ON a.agency_id = r.agency_id "
                "WHERE t.first_dep <= ? AND t.last_arr >= ?",
                (t + margin_s, t - margin_s),
            ).fetchall()
            for r in rows:
                if self.is_active(r["service_id"], day):
                    out.append({
                        "trip_id": r["trip_id"], "service_date": day, "base": base,
                        "first_dep": r["first_dep"], "last_arr": r["last_arr"],
                        "origin_stop": r["origin_stop"], "dest_stop": r["dest_stop"],
                        "line": (r["short_name"] or "").upper(), "noc": (r["noc"] or "").upper(),
                    })
        return out

    def trip_stops(self, conn, trip_id):
        return [tuple(r) for r in conn.execute(
            "SELECT st.seq, st.stop_id, s.lat, s.lon, st.arr, st.dep FROM stop_times st "
            "JOIN stops s ON s.stop_id = st.stop_id WHERE st.trip_id = ? ORDER BY st.seq",
            (trip_id,),
        )]


def _line_sort_key(line):
    digits = "".join(c for c in line if c.isdigit())
    return (int(digits) if digits else 9999, line)
