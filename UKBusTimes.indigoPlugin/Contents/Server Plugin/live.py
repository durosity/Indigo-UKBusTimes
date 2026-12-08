"""
UK Bus Times - live vehicle positions from BODS (SIRI-VM) and matching them
to scheduled trips.

BODS gives positions, not arrival predictions. For each vehicle we work out
which scheduled trip it is running, where it is along that trip, and how
early or late it is at that point. That delay is then carried forward to
the stops ahead of it.
"""

import datetime
import math
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UTC = datetime.timezone.utc
SIRI_URL = "https://data.bus-data.dft.gov.uk/api/v1/datafeed/"
USER_AGENT = "Indigo-UKBusTimes/1.0"

STALE_AFTER_S = 300          # ignore positions older than this
MAX_ROUTE_DIST_M = 300       # vehicle must be this close to the route line
MAX_EARLY_S = 420            # plausible range of running early/late
MAX_LATE_S = 3600
EARLY_CLAMP_S = 300          # never predict more than 5 min early


class AuthError(Exception):
    pass


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child(el, *path):
    """Namespace-agnostic child lookup."""
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if _local(c.tag) == name), None)
    return el


def _text(el, *path):
    found = _child(el, *path)
    return found.text.strip() if found is not None and found.text else ""


def parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def fetch(api_key, bbox, operators=None, timeout=20):
    """bbox: (min_lat, min_lon, max_lat, max_lon). Returns raw XML bytes."""
    min_lat, min_lon, max_lat, max_lon = bbox
    params = {
        "api_key": api_key,
        # BODS order is minLongitude,minLatitude,maxLongitude,maxLatitude
        "boundingBox": f"{min_lon:.5f},{min_lat:.5f},{max_lon:.5f},{max_lat:.5f}",
    }
    if operators:
        params["operatorRef"] = ",".join(sorted(operators))
    url = SIRI_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/xml, */*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as err:
        if err.code in (401, 403):
            raise AuthError(f"BODS rejected the API key (HTTP {err.code})") from err
        raise


def parse(xml_bytes):
    root = ET.fromstring(xml_bytes)
    vehicles = []
    for va in root.iter():
        if _local(va.tag) != "VehicleActivity":
            continue
        mvj = _child(va, "MonitoredVehicleJourney")
        if mvj is None:
            continue
        try:
            lat = float(_text(mvj, "VehicleLocation", "Latitude"))
            lon = float(_text(mvj, "VehicleLocation", "Longitude"))
        except ValueError:
            continue
        vehicles.append({
            "recorded": parse_time(_text(va, "RecordedAtTime")),
            "line": _text(mvj, "LineRef").upper(),
            "published_line": _text(mvj, "PublishedLineName").upper(),
            "direction": _text(mvj, "DirectionRef").lower(),
            "operator": _text(mvj, "OperatorRef").upper(),
            "origin_ref": _text(mvj, "OriginRef"),
            "origin_name": _text(mvj, "OriginName"),
            "destination_ref": _text(mvj, "DestinationRef"),
            "destination_name": _text(mvj, "DestinationName"),
            "origin_aimed": parse_time(_text(mvj, "OriginAimedDepartureTime")),
            "journey_ref": _text(mvj, "FramedVehicleJourneyRef", "DatedVehicleJourneyRef"),
            "block_ref": _text(mvj, "BlockRef"),
            "vehicle_ref": _text(mvj, "VehicleRef"),
            "bearing": _text(mvj, "Bearing"),
            "lat": lat,
            "lon": lon,
        })
    return vehicles


# ---------------------------------------------------------------- geometry
def _xy(lat, lon, lat0):
    return lon * 111320.0 * math.cos(math.radians(lat0)), lat * 110540.0


def locate_on_trip(stops, lat, lon, recorded, base):
    """Project a vehicle onto a trip's stop-to-stop line.

    stops: [(seq, stop_id, lat, lon, arr, dep), ...] in order.
    Returns dict(index, along_m, seg_len_m, dist_m, delay_s) or None.
    index is the stop the vehicle has most recently passed (0-based).
    """
    if len(stops) < 2:
        return None
    lat0 = stops[0][2]
    px, py = _xy(lat, lon, lat0)
    candidates = []
    for i in range(len(stops) - 1):
        ax, ay = _xy(stops[i][2], stops[i][3], lat0)
        bx, by = _xy(stops[i + 1][2], stops[i + 1][3], lat0)
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
        cx, cy = ax + t * dx, ay + t * dy
        dist = math.hypot(px - cx, py - cy)
        sched = stops[i][5] + t * (stops[i + 1][4] - stops[i][5])
        candidates.append((dist, i, t, math.sqrt(seg2), sched))
    best_dist = min(c[0] for c in candidates)
    if best_dist > MAX_ROUTE_DIST_M:
        return None
    # Among segments near the vehicle, prefer the one whose scheduled time is
    # closest to now. That sorts out loops and routes that double back.
    near = [c for c in candidates if c[0] <= best_dist + 150]
    rec_s = (recorded - base).total_seconds()
    dist, i, t, seg_len, sched = min(near, key=lambda c: abs(rec_s - c[4]))
    delay = rec_s - sched
    # Sitting at the start of the route before departure: it will leave on time
    if i == 0 and t < 0.05 and delay < 0:
        delay = 0.0
    return {"index": i, "along_m": t * seg_len, "seg_len_m": seg_len,
            "dist_m": dist, "delay_s": delay}


# ---------------------------------------------------------------- matching
class Matcher:
    def __init__(self, timetable, logger):
        self.tt = timetable
        self.logger = logger
        self._stops_cache = {}

    def reset(self):
        self._stops_cache = {}

    def _stops(self, conn, trip_id):
        s = self._stops_cache.get(trip_id)
        if s is None:
            if len(self._stops_cache) > 3000:
                self._stops_cache.clear()
            s = self._stops_cache[trip_id] = self.tt.trip_stops(conn, trip_id)
        return s

    def match(self, conn, vehicles, now):
        """Returns ({(trip_id, service_date): live}, stats).

        Vehicles that identify their journey (origin departure time) are
        matched first. The rest are assigned by position, best fit first,
        one vehicle per trip. Assigning them together matters on frequent
        routes, where a late bus can look like the next one running early.
        """
        running = self.tt.trips_running(conn, now)
        by_line = {}
        for trip in running:
            by_line.setdefault(trip["line"], []).append(trip)

        stats = {"vehicles": len(vehicles), "stale": 0, "no_line": 0,
                 "journey": 0, "position": 0, "unmatched": 0, "untracked": 0}
        claims = {}
        leftovers = []
        for v in vehicles:
            rec = v["recorded"]
            if rec is None or (now - rec).total_seconds() > STALE_AFTER_S:
                stats["stale"] += 1
                v["result"] = "stale"
                continue
            cands = by_line.get(v["line"]) or by_line.get(v["published_line"])
            if not cands:
                stats["no_line"] += 1
                v["result"] = "no running trip on this line passes your stops"
                continue
            if v["operator"]:
                same_op = [c for c in cands if c["noc"] == v["operator"]]
                if same_op:
                    cands = same_op
            hit = self._match_journey(conn, v, cands)
            if hit:
                trip, loc = hit
                key = (trip["trip_id"], trip["service_date"])
                live = self._live(v, trip, loc, "journey")
                if key not in claims or _better(live, claims[key]):
                    claims[key] = live
                v["result"] = "journey"
            elif v["origin_aimed"] is not None:
                # The vehicle says which journey it's on, and it isn't one that
                # serves our stops (e.g. the other direction, or a short working).
                # Matching it by position would attach it to the wrong trip.
                stats["untracked"] += 1
                v["result"] = "journey doesn't serve your stops"
            else:
                leftovers.append((v, cands))

        options = []
        for n, (v, cands) in enumerate(leftovers):
            # Narrow by destination only when the feed's codes match the timetable's
            dest = v["destination_ref"].upper()
            same_dest = [c for c in cands if dest and (c["dest_stop"] or "").upper() == dest]
            for c in same_dest or cands:
                if (c["trip_id"], c["service_date"]) in claims:
                    continue
                loc = locate_on_trip(self._stops(conn, c["trip_id"]), v["lat"], v["lon"], v["recorded"], c["base"])
                if loc is None or not (-MAX_EARLY_S <= loc["delay_s"] <= MAX_LATE_S):
                    continue
                # running early is much rarer than running late, so weight it
                d = loc["delay_s"]
                score = (2 * -d if d < 0 else d) + loc["dist_m"] * 0.5
                options.append((score, n, c, loc))
        options.sort(key=lambda o: o[0])
        assigned = set()
        for score, n, c, loc in options:
            key = (c["trip_id"], c["service_date"])
            if n in assigned or key in claims:
                continue
            assigned.add(n)
            claims[key] = self._live(leftovers[n][0], c, loc, "position")
            leftovers[n][0]["result"] = "position"
        for n, (v, _) in enumerate(leftovers):
            if n not in assigned:
                v["result"] = "no trip fits its position"
        stats["unmatched"] = len(leftovers) - len(assigned)
        for live in claims.values():
            stats[live["quality"]] += 1
        return claims, stats

    @staticmethod
    def _live(v, trip, loc, quality):
        return {
            "trip_id": trip["trip_id"],
            "service_date": trip["service_date"],
            "vehicle": v["vehicle_ref"],
            "recorded": v["recorded"],
            "delay_s": max(loc["delay_s"], -EARLY_CLAMP_S),
            "index": loc["index"],
            "along_m": loc["along_m"],
            "quality": quality,
            "lat": v["lat"],
            "lon": v["lon"],
        }

    def _match_journey(self, conn, v, cands):
        """Strong match: the vehicle's origin departure time equals the trip's."""
        if v["origin_aimed"] is None:
            return None
        best = None
        for c in cands:
            sched_origin = c["base"] + datetime.timedelta(seconds=c["first_dep"])
            diff = abs((v["origin_aimed"] - sched_origin).total_seconds())
            if diff > 60:
                continue
            if v["origin_ref"] and c["origin_stop"] and v["origin_ref"].upper() != c["origin_stop"].upper():
                continue
            if best is None or diff < best[0]:
                best = (diff, c)
        if best is None:
            return None
        trip = best[1]
        loc = locate_on_trip(self._stops(conn, trip["trip_id"]), v["lat"], v["lon"], v["recorded"], trip["base"])
        if loc is None:
            return None
        return trip, loc

    def stop_index(self, conn, trip_id, seq):
        for i, s in enumerate(self._stops(conn, trip_id)):
            if s[0] == seq:
                return i
        return None


def _better(a, b):
    if a["quality"] != b["quality"]:
        return a["quality"] == "journey"
    return a["recorded"] > b["recorded"]
