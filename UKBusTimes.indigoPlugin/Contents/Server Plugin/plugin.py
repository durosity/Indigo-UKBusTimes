#! /usr/bin/env python
"""
UK Bus Times - Indigo plugin
Next departures at any bus stop in England, Scotland or Wales, from the
DfT Bus Open Data Service (BODS): GTFS timetables plus live SIRI-VM
vehicle positions.

MIT License - durosity
"""

import datetime
import math
import os
import threading
import time
import traceback
from collections import Counter

import indigo  # noqa

import live
from timetable import TZ, UTC, SCHEMA_VERSION, BuildCancelled, Timetable

DEP_COUNT = 3
UPDATE_EVERY_S = 15
SCHEDULED_GRACE_S = 60      # keep a scheduled-only departure this long after its time
WARN_AFTER_FAILURES = 3     # consecutive live feed failures before a warning
PASSED_STOP_M = 60          # vehicle this far beyond the stop counts as departed

REGIONS = {
    "north_east": "North East", "north_west": "North West", "yorkshire": "Yorkshire",
    "east_midlands": "East Midlands", "west_midlands": "West Midlands",
    "east_anglia": "East Anglia", "south_east": "South East", "south_west": "South West",
    "london": "London", "scotland": "Scotland", "wales": "Wales",
}


def _int(value, default, lo=None, hi=None):
    try:
        v = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _lines(text):
    return {p.strip().upper() for p in (text or "").replace(";", ",").split(",") if p.strip()}


def _hhmm(dt):
    return dt.astimezone(TZ).strftime("%H:%M") if dt else ""


class Plugin(indigo.PluginBase):

    def __init__(self, plugin_id, plugin_display_name, plugin_version, plugin_prefs, **kwargs):
        super().__init__(plugin_id, plugin_display_name, plugin_version, plugin_prefs, **kwargs)
        self.debug = bool(plugin_prefs.get("showDebugInfo", False))
        folder = os.path.join(indigo.server.getInstallFolderPath(), "Preferences", "Plugins", plugin_id)
        self.tt = Timetable(folder, self.logger)
        self.matcher = live.Matcher(self.tt, self.logger)

        self.conn = None
        self.loaded_built_at = None
        self.devices = {}               # dev.id -> config
        self.triggers = {}              # trigger.id -> trigger
        self.trigger_prev = {}          # (trigger.id, key) -> previous minutes
        self.last_bus = {}              # dev.id -> (scheduled, line, service_date) or None

        self.live = {}
        self.live_stats = {}
        self.next_fetch = 0.0
        self.fetch_failures = 0
        self.live_blocked = ""          # set when the API key is rejected
        self.last_update = 0.0
        self.force_update = False

        self.work_lock = threading.Lock()
        self.worker = None
        self.pending = None             # "download" or "build"
        self.reload_needed = False
        self.stopping = False
        self.last_tt_check = 0.0

    # ======================================================== lifecycle
    def startup(self):
        self.logger.info(f"{self.pluginDisplayName} {self.pluginVersion} starting "
                         f"({REGIONS.get(self.region, self.region)} timetable)")
        if not self.api_key:
            self.logger.info("No BODS API key set: departures will be timetable-only until one is added "
                             "in the plugin configuration")

    def shutdown(self):
        self.stopping = True

    @property
    def region(self):
        return self.pluginPrefs.get("region", "north_east")

    @property
    def api_key(self):
        return (self.pluginPrefs.get("apiKey") or "").strip()

    @property
    def live_enabled(self):
        return bool(self.api_key) and bool(self.pluginPrefs.get("liveEnabled", True)) and not self.live_blocked

    def runConcurrentThread(self):
        try:
            while True:
                try:
                    self._tick()
                except Exception as err:
                    self.logger.error(f"Update cycle failed: {err}")
                    self.logger.debug(traceback.format_exc())
                self.sleep(5)
        except self.StopThread:
            self.stopping = True

    # ================================================== timetable worker
    def _wanted_stops(self):
        return {cfg["stop_id"] for cfg in self.devices.values() if cfg.get("stop_id")}

    def request_timetable(self, kind):
        """kind: 'download' (fetch a fresh zip, then build) or 'build'."""
        with self.work_lock:
            if self.worker and self.worker.is_alive():
                if kind == "download" or self.pending is None:
                    self.pending = kind
                return
            self.worker = threading.Thread(target=self._worker, args=(kind,), daemon=True)
            self.worker.start()

    def _worker(self, kind):
        while kind and not self.stopping:
            region = self.region
            try:
                if kind == "download":
                    old_version = self.tt.read_meta(region).get("feed_version", "")
                    zpath = self.tt.download(region, lambda: self.stopping)
                    self.pluginPrefs["lastDownload"] = datetime.datetime.now(TZ).date().isoformat()
                    new_version = self.tt.feed_version(zpath)
                    meta = self.tt.read_meta(region)
                    if (new_version and new_version == old_version
                            and meta.get("schema") == SCHEMA_VERSION
                            and self._wanted_stops() <= set(meta.get("stops_built", "").split(","))):
                        self.logger.info(f"Timetable unchanged (version {new_version})")
                    else:
                        self.tt.build(region, self._wanted_stops(), lambda: self.stopping)
                        self.reload_needed = True
                else:
                    if os.path.exists(self.tt.zip_path(region)):
                        self.tt.build(region, self._wanted_stops(), lambda: self.stopping)
                        self.reload_needed = True
                    else:
                        with self.work_lock:
                            self.pending = "download"
            except BuildCancelled:
                return
            except Exception as err:
                self.logger.error(f"Timetable {kind} failed: {err}")
                self.logger.debug(traceback.format_exc())
                self.pluginPrefs["lastDownloadAttempt"] = time.time()
            with self.work_lock:
                kind, self.pending = self.pending, None
                if not kind:
                    self.worker = None

    def _worker_busy(self):
        return bool(self.worker and self.worker.is_alive())

    def _check_timetable(self):
        """Decide whether a download or rebuild is due."""
        if self._worker_busy():
            return
        region = self.region
        if not os.path.exists(self.tt.zip_path(region)):
            # don't hammer BODS if downloads keep failing
            if time.time() - float(self.pluginPrefs.get("lastDownloadAttempt", 0) or 0) > 900:
                self.request_timetable("download")
            return

        now_local = datetime.datetime.now(TZ)
        refresh_days = _int(self.pluginPrefs.get("refreshDays", 1), 1, 1, 14)
        refresh_hour = _int(self.pluginPrefs.get("refreshHour", 4), 4, 0, 23)
        try:
            last = datetime.date.fromisoformat(self.pluginPrefs.get("lastDownload", ""))
        except ValueError:
            last = datetime.date.min
        failed_recently = time.time() - float(self.pluginPrefs.get("lastDownloadAttempt", 0) or 0) < 3600
        if ((now_local.date() - last).days >= refresh_days and now_local.hour >= refresh_hour
                and not failed_recently):
            self.request_timetable("download")
            return

        meta = self.tt.read_meta(region)
        if (not meta or meta.get("schema") != SCHEMA_VERSION or meta.get("region") != region
                or not self._wanted_stops() <= set(meta.get("stops_built", "").split(","))):
            self.request_timetable("build")
            return
        if self.conn is None or meta.get("built_at") != self.loaded_built_at:
            self.reload_needed = True

    def _reload(self):
        self.reload_needed = False
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        conn = self.tt.connect(self.region)
        if conn is None:
            return
        try:
            self.tt.load(conn)
        except Exception as err:
            self.logger.error(f"Could not open timetable cache: {err}")
            conn.close()
            return
        self.conn = conn
        self.loaded_built_at = self.tt.meta.get("built_at")
        self.matcher.reset()
        self.last_bus = {}
        for dev_id in list(self.devices):
            if dev_id in indigo.devices:
                self._configure_device(indigo.devices[dev_id])
        self.logger.debug(f"Timetable cache loaded (feed {self.tt.meta.get('feed_version', '?')})")
        self.force_update = True

    # ========================================================== cycle
    def _tick(self):
        if time.time() - self.last_tt_check >= 60 or self.conn is None:
            self.last_tt_check = time.time()
            self._check_timetable()
        if self.reload_needed:
            self._reload()
        if self.conn is None:
            self._show_waiting()
            return

        now = datetime.datetime.now(UTC)
        got_live = False
        if self.live_enabled and self.devices and time.time() >= self.next_fetch:
            got_live = self._poll_live(now)

        if got_live or self.force_update or time.time() - self.last_update >= UPDATE_EVERY_S:
            self.force_update = False
            self.last_update = time.time()
            for dev_id in list(self.devices):
                if dev_id not in indigo.devices:
                    continue
                try:
                    self._update_device(indigo.devices[dev_id], now)
                except Exception as err:
                    self.logger.error(f"\"{indigo.devices[dev_id].name}\": update failed: {err}")
                    self.logger.debug(traceback.format_exc())

    def _show_waiting(self):
        msg = "Downloading timetable…" if self._worker_busy() else "Waiting for timetable"
        for dev_id in list(self.devices):
            if dev_id in indigo.devices:
                dev = indigo.devices[dev_id]
                if dev.states.get("displayStatus") != msg:
                    dev.updateStateOnServer("displayStatus", msg)
                    dev.updateStateImageOnServer(indigo.kStateImageSel.TimerOff)

    # ----------------------------------------------------------- live
    def _live_bbox(self):
        """Stops ± live radius, clipped to the extent of the routes serving them."""
        coords = [(c["lat"], c["lon"]) for c in self.devices.values() if c.get("lat") is not None]
        if not coords:
            return None
        radius_km = max(1.0, min(100.0, float(self.pluginPrefs.get("liveRadiusKm", 15) or 15)))
        dlat = radius_km / 111.0
        mid = sum(c[0] for c in coords) / len(coords)
        dlon = radius_km / (111.0 * math.cos(math.radians(mid)))
        box = [min(c[0] for c in coords) - dlat, min(c[1] for c in coords) - dlon,
               max(c[0] for c in coords) + dlat, max(c[1] for c in coords) + dlon]
        route_box = self.tt.bbox()
        if route_box:
            pad = 0.01
            clipped = [max(box[0], route_box[0] - pad), max(box[1], route_box[1] - pad),
                       min(box[2], route_box[2] + pad), min(box[3], route_box[3] + pad)]
            if clipped[0] < clipped[2] and clipped[1] < clipped[3]:
                box = clipped
        return tuple(box)

    def _poll_live(self, now):
        poll_s = _int(self.pluginPrefs.get("pollInterval", 30), 30, 15, 600)
        bbox = self._live_bbox()
        if bbox is None:
            self.next_fetch = time.time() + poll_s
            return False
        try:
            raw = live.fetch(self.api_key, bbox)
            vehicles = live.parse(raw)
            self.live, self.live_stats = self.matcher.match(self.conn, vehicles, datetime.datetime.now(UTC))
        except live.AuthError as err:
            self.live_blocked = str(err)
            self.live = {}
            self.logger.error(f"{err}. Live times are off until the key is changed in the plugin configuration.")
            return False
        except Exception as err:
            # Brief hiccups (a DNS blip, a slow response) are retried quietly at
            # the normal interval. Only a run of failures is worth a warning,
            # after which retries back off.
            self.fetch_failures += 1
            if self.fetch_failures < WARN_AFTER_FAILURES:
                backoff = poll_s
            else:
                backoff = min(poll_s * (2 ** (self.fetch_failures - WARN_AFTER_FAILURES + 1)), 600)
            self.next_fetch = time.time() + backoff
            if self.fetch_failures == WARN_AFTER_FAILURES:
                self.logger.warning(f"Live feed unavailable ({err}); showing timetable times, retrying")
            else:
                self.logger.debug(f"Live feed unavailable ({err}), failure {self.fetch_failures}; "
                                  f"next try in {backoff:.0f}s")
            # keep previous matches until they go stale
            self.live = {k: v for k, v in self.live.items()
                         if (now - v["recorded"]).total_seconds() <= live.STALE_AFTER_S}
            return False
        if self.fetch_failures >= WARN_AFTER_FAILURES:
            self.logger.info("Live feed restored")
        self.fetch_failures = 0
        self.next_fetch = time.time() + poll_s
        s = self.live_stats
        self.logger.debug(f"Live: {s['vehicles']} vehicles, {s['journey']} matched by journey, "
                          f"{s['position']} by position, {s['unmatched']} unmatched, {s['stale']} stale")
        return True

    # --------------------------------------------------------- devices
    def _configure_device(self, dev):
        props = dev.pluginProps
        cfg = {
            "stop_id": props.get("stopId", ""),
            "lines": _lines(props.get("lineFilter", "")),
            "lookahead": _int(props.get("lookahead", 120), 120, 10, 720),
            "lat": None, "lon": None, "name": "",
        }
        if self.conn is not None and cfg["stop_id"]:
            row = self.tt.stop(self.conn, cfg["stop_id"])
            if row is not None:
                cfg.update(stop_id=row["stop_id"], lat=row["lat"], lon=row["lon"], name=row["name"])
                if props.get("stopId") != row["stop_id"]:
                    # entered as an SMS code before the timetable arrived: store the ATCO code
                    props["stopId"] = props["address"] = row["stop_id"]
                    self.devices[dev.id] = cfg
                    dev.replacePluginPropsOnServer(props)
                if row["platform"]:
                    cfg["name"] += f" (Stand {row['platform']})"
            else:
                self.logger.warning(f"\"{dev.name}\": stop {cfg['stop_id']} isn't in the "
                                    f"{REGIONS.get(self.region, self.region)} timetable")
        self.devices[dev.id] = cfg
        if cfg["name"]:
            dev.updateStatesOnServer([
                {"key": "stopName", "value": cfg["name"]},
                {"key": "stopCode", "value": cfg["stop_id"]},
            ])
        return cfg

    def deviceStartComm(self, dev):
        dev.stateListOrDisplayStateIdChanged()
        cfg = self._configure_device(dev)
        if cfg["stop_id"] and self.tt.stop_ids_built and cfg["stop_id"] not in self.tt.stop_ids_built:
            self.logger.info(f"\"{dev.name}\": adding stop {cfg['stop_id']} to the timetable cache")
            self.request_timetable("build")
        self.last_tt_check = 0
        self.force_update = True

    def deviceStopComm(self, dev):
        self.devices.pop(dev.id, None)
        self.last_bus.pop(dev.id, None)

    def _departures(self, dev_id, now):
        """Scheduled departures with live adjustments applied, soonest first."""
        cfg = self.devices[dev_id]
        deps = self.tt.departures(self.conn, cfg["stop_id"], now, back_s=3600,
                                  ahead_s=cfg["lookahead"] * 60, lines=cfg["lines"])
        out = []
        for d in deps:
            lv = self.live.get((d["trip_id"], d["service_date"]))
            if lv and (now - lv["recorded"]).total_seconds() > live.STALE_AFTER_S:
                lv = None
            d.update(expected=d["scheduled"], live=False, delay_s=0, vehicle="", quality="")
            if lv:
                idx = self.matcher.stop_index(self.conn, d["trip_id"], d["seq"])
                if idx is not None:
                    if lv["index"] > idx or (lv["index"] == idx and lv["along_m"] > PASSED_STOP_M):
                        continue  # already been and gone
                    d.update(live=True, delay_s=lv["delay_s"], vehicle=lv["vehicle"], quality=lv["quality"],
                             expected=max(now, d["scheduled"] + datetime.timedelta(seconds=lv["delay_s"])))
            if not d["live"] and (now - d["scheduled"]).total_seconds() > SCHEDULED_GRACE_S:
                continue
            d["minutes"] = max(0, int((d["expected"] - now).total_seconds() // 60))
            out.append(d)
        out.sort(key=lambda x: x["expected"])
        return out

    def _last_bus(self, dev_id, now):
        cached = self.last_bus.get(dev_id)
        if cached is not None and cached[0] >= now - datetime.timedelta(minutes=30):
            return cached
        cfg = self.devices[dev_id]
        today = now.astimezone(TZ).date()
        result = None
        for day in (today - datetime.timedelta(days=1), today, today + datetime.timedelta(days=1)):
            found = self.tt.last_departure(self.conn, cfg["stop_id"], day, cfg["lines"])
            if found and found[0] >= now - datetime.timedelta(minutes=1):
                result = (found[0], found[1], day)
                break
        self.last_bus[dev_id] = result
        return result

    @staticmethod
    def _when(d):
        if d["minutes"] == 0:
            return "Due"
        if d["live"]:
            return f"{d['minutes']} min"
        return _hhmm(d["scheduled"])

    def _update_device(self, dev, now):
        cfg = self.devices.get(dev.id)
        if not cfg or not cfg["stop_id"]:
            return
        if cfg["lat"] is None:
            dev.updateStateOnServer("displayStatus", "Stop not found")
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorTripped)
            return

        deps = self._departures(dev.id, now)
        last = self._last_bus(dev.id, now)
        last_expected = None
        if last:
            for d in deps:
                if d["scheduled"] == last[0] and d["service_date"] == last[2]:
                    d["is_last"] = True
                    last_expected = d["expected"]
                    break
            if last_expected is None:
                last_expected = last[0]

        states = []
        for n in range(1, DEP_COUNT + 1):
            d = deps[n - 1] if len(deps) >= n else None
            p = f"dep{n}_"
            if d:
                display = f"{d['line']} {d['destination']} · {self._when(d)}"
                states += [
                    {"key": p + "line", "value": d["line"]},
                    {"key": p + "destination", "value": d["destination"]},
                    {"key": p + "operator", "value": d["operator"]},
                    {"key": p + "scheduled", "value": _hhmm(d["scheduled"])},
                    {"key": p + "expected", "value": _hhmm(d["expected"])},
                    {"key": p + "minutes", "value": d["minutes"]},
                    {"key": p + "live", "value": d["live"]},
                    {"key": p + "delay", "value": int(round(d["delay_s"] / 60.0))},
                    {"key": p + "vehicle", "value": d["vehicle"]},
                    {"key": p + "display", "value": display},
                ]
            else:
                states += [{"key": p + k, "value": ""} for k in
                           ("line", "destination", "operator", "scheduled", "expected", "vehicle", "display")]
                states += [{"key": p + "minutes", "value": -1}, {"key": p + "live", "value": False},
                           {"key": p + "delay", "value": 0}]

        states += [
            {"key": "displayStatus", "value": (f"{deps[0]['line']} {deps[0]['destination']} · "
                                               f"{self._when(deps[0])}") if deps else "No buses"},
            {"key": "departureCount", "value": len(deps)},
            {"key": "liveCount", "value": sum(1 for d in deps if d["live"])},
            {"key": "lastBusTime", "value": _hhmm(last[0]) if last else ""},
            {"key": "lastBusLine", "value": last[1] if last else ""},
            {"key": "lastBusMinutes", "value": max(0, int((last_expected - now).total_seconds() // 60))
                if last_expected else -1},
            {"key": "liveStatus", "value": self._live_status()},
            {"key": "lastUpdate", "value": _hhmm(now) + now.astimezone(TZ).strftime(":%S")},
        ]
        dev.updateStatesOnServer(states)
        if deps and deps[0]["live"]:
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorOn)
        elif deps:
            dev.updateStateImageOnServer(indigo.kStateImageSel.TimerOn)
        else:
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorOff)

        self._check_triggers(dev, deps, last, last_expected, now)

    def _live_status(self):
        if not self.api_key:
            return "No API key"
        if self.live_blocked:
            return "API key rejected"
        if not self.pluginPrefs.get("liveEnabled", True):
            return "Off"
        if self.fetch_failures >= WARN_AFTER_FAILURES:
            return "Feed unavailable"
        return "OK"

    # -------------------------------------------------------- triggers
    def triggerStartProcessing(self, trigger):
        self.triggers[trigger.id] = trigger

    def triggerStopProcessing(self, trigger):
        self.triggers.pop(trigger.id, None)
        self.trigger_prev = {k: v for k, v in self.trigger_prev.items() if k[0] != trigger.id}

    def _crossed(self, trig_id, key, minutes, threshold):
        """True when minutes drops to/below threshold, having been above it.
        Avoids firing on startup for a bus that's already close."""
        prev = self.trigger_prev.get((trig_id, key))
        self.trigger_prev[(trig_id, key)] = minutes
        return prev is not None and prev > threshold >= minutes

    def _check_triggers(self, dev, deps, last, last_expected, now):
        for trig in list(self.triggers.values()):
            props = trig.pluginProps
            if _int(props.get("stopDevice", 0), 0) != dev.id:
                continue
            threshold = _int(props.get("minutes", 5), 5, 0, 240)
            if trig.pluginTypeId == "busDue":
                lines = _lines(props.get("lineFilter", ""))
                live_only = bool(props.get("liveOnly", False))
                for d in deps:
                    if lines and d["line"].upper() not in lines:
                        continue
                    if live_only and not d["live"]:
                        continue
                    key = (d["trip_id"], d["service_date"])
                    if self._crossed(trig.id, key, d["minutes"], threshold):
                        self.logger.debug(f"Trigger \"{trig.name}\": {d['line']} {d['destination']} "
                                          f"{d['minutes']} min away")
                        indigo.trigger.execute(trig)
            elif trig.pluginTypeId == "lastBus" and last and last_expected:
                minutes = max(0, int((last_expected - now).total_seconds() // 60))
                if self._crossed(trig.id, ("last", last[2]), minutes, threshold):
                    self.logger.debug(f"Trigger \"{trig.name}\": last bus ({last[1]}) {minutes} min away")
                    indigo.trigger.execute(trig)

        # forget entries for buses long gone
        if len(self.trigger_prev) > 2000:
            self.trigger_prev.clear()

    # ============================================================ config UI
    def stopList(self, filter="", valuesDict=None, typeId="", targetId=0):
        conn = self.tt.connect(self.region)
        if conn is None:
            return [("", "Timetable still downloading – close and reopen this dialog shortly")]
        try:
            search = (valuesDict or {}).get("searchText", "").strip()
            items = []
            if search:
                for r in self.tt.search_stops(conn, search):
                    items.append((r["stop_id"], self._stop_label(r)))
                if not items:
                    items.append(("", f"No stops matching \"{search}\""))
            else:
                try:
                    lat, lon = indigo.server.getLatitudeAndLongitude()
                except Exception:
                    lat = lon = None
                if lat is None or (lat == 0 and lon == 0):
                    return [("", "Set your location in Indigo, or search by name above")]
                for dist, r in self.tt.stops_near(conn, lat, lon):
                    items.append((r["stop_id"], f"{dist:,.0f} m · {self._stop_label(r)}"))
                if not items:
                    items.append(("", "No stops within 800 m of home – search by name above"))
            current = (valuesDict or {}).get("stopId", "")
            if current and current not in {i[0] for i in items}:
                row = self.tt.stop(conn, current)
                if row is not None:
                    items.insert(0, (row["stop_id"], self._stop_label(row)))
            return items
        finally:
            conn.close()

    @staticmethod
    def _stop_label(r):
        name = r["name"] + (f" (Stand {r['platform']})" if r["platform"] else "")
        return f"{name} – {r['lines']} [{r['stop_id']}]" if r["lines"] else f"{name} [{r['stop_id']}]"

    def searchStops(self, valuesDict, typeId="", devId=0):
        return valuesDict

    def stopSelected(self, valuesDict, typeId="", devId=0):
        if valuesDict.get("stopMenu"):
            valuesDict["stopId"] = valuesDict["stopMenu"]
            valuesDict["stopCode"] = ""
        return valuesDict

    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        errors = indigo.Dict()
        ref = (valuesDict.get("stopCode", "") or "").strip() or valuesDict.get("stopMenu", "") \
            or valuesDict.get("stopId", "")
        if not ref:
            errors["stopMenu"] = "Choose a stop from the list, or enter its ATCO or SMS code"
            return False, valuesDict, errors
        conn = self.tt.connect(self.region)
        if conn is None:
            self.logger.warning("Timetable not downloaded yet; the stop code will be checked once it is")
            stop_id = ref.upper()
        else:
            try:
                row = self.tt.stop(conn, ref)
            finally:
                conn.close()
            if row is None:
                errors["stopCode"] = f"No stop \"{ref}\" in the {REGIONS.get(self.region, self.region)} timetable"
                return False, valuesDict, errors
            stop_id = row["stop_id"]
        valuesDict["stopId"] = stop_id
        valuesDict["address"] = stop_id
        valuesDict["lineFilter"] = ", ".join(sorted(_lines(valuesDict.get("lineFilter", ""))))
        lookahead = _int(valuesDict.get("lookahead", 120), -1)
        if not 10 <= lookahead <= 720:
            errors["lookahead"] = "Enter a number of minutes between 10 and 720"
            return False, valuesDict, errors
        return True, valuesDict

    def validateEventConfigUi(self, valuesDict, typeId, eventId):
        errors = indigo.Dict()
        if not valuesDict.get("stopDevice"):
            errors["stopDevice"] = "Choose a Bus Stop device"
        if not 0 <= _int(valuesDict.get("minutes", ""), -1) <= 240:
            errors["minutes"] = "Enter a number of minutes between 0 and 240"
        if errors:
            return False, valuesDict, errors
        valuesDict["lineFilter"] = ", ".join(sorted(_lines(valuesDict.get("lineFilter", ""))))
        return True, valuesDict

    def validatePrefsConfigUi(self, valuesDict):
        errors = indigo.Dict()
        try:
            radius = float(valuesDict.get("liveRadiusKm", 15))
            if not 1 <= radius <= 100:
                raise ValueError
        except ValueError:
            errors["liveRadiusKm"] = "Enter a distance between 1 and 100 km"
        if errors:
            return False, valuesDict, errors
        valuesDict["apiKey"] = (valuesDict.get("apiKey") or "").strip()
        return True, valuesDict

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if userCancelled:
            return
        self.debug = bool(valuesDict.get("showDebugInfo", False))
        self.live_blocked = ""
        self.fetch_failures = 0
        self.next_fetch = 0
        if not valuesDict.get("liveEnabled", True) or not valuesDict.get("apiKey"):
            self.live = {}
        if valuesDict.get("region") != self.tt.meta.get("region"):
            self.logger.info(f"Region set to {REGIONS.get(valuesDict.get('region'), '?')}; fetching its timetable")
            if self.conn is not None:
                self.conn.close()
                self.conn = None
            self.loaded_built_at = None
            self.live = {}
            self.request_timetable("download")
        self.force_update = True

    # ========================================================= menu / actions
    def menuUpdateTimetable(self):
        self.logger.info("Fetching the latest timetable from BODS")
        self.request_timetable("download")
        return True

    def menuRebuildCache(self):
        self.logger.info("Rebuilding the timetable cache")
        self.request_timetable("build")
        return True

    def menuToggleDebug(self):
        self.debug = not self.debug
        self.pluginPrefs["showDebugInfo"] = self.debug
        self.logger.info(f"Debug logging {'on' if self.debug else 'off'}")
        return True

    def actionRefresh(self, action, dev=None):
        self.next_fetch = 0
        self.force_update = True

    def menuLiveDiagnostics(self):
        """Fetch the live feed once and report what the operators actually send,
        and how well it matches the timetable."""
        if not self.api_key:
            self.logger.error("Add a BODS API key in the plugin configuration first")
            return True
        bbox = self._live_bbox()
        conn = self.tt.connect(self.region) if self.conn is not None else None
        if bbox is None or conn is None:
            self.logger.error("Needs the timetable loaded and at least one Bus Stop device")
            return True
        try:
            raw = live.fetch(self.api_key, bbox)
            vehicles = live.parse(raw)
            matches, stats = live.Matcher(self.tt, self.logger).match(conn, vehicles, datetime.datetime.now(UTC))
        except Exception as err:
            self.logger.error(f"Live diagnostics failed: {err}")
            return True
        finally:
            conn.close()

        n = len(vehicles) or 1
        fields = ("origin_aimed", "origin_ref", "destination_ref", "journey_ref", "direction",
                  "operator", "block_ref")
        lines = [f"Live feed diagnostics: {len(vehicles)} vehicles in "
                 f"{bbox[0]:.3f},{bbox[1]:.3f} → {bbox[2]:.3f},{bbox[3]:.3f} ({len(raw) / 1024:.0f} KB)"]
        lines.append("  Fields populated: " + ", ".join(
            f"{f} {100 * sum(1 for v in vehicles if v[f]) // n}%" for f in fields))
        ops = Counter(v["operator"] or "?" for v in vehicles)
        lines.append("  Operators: " + ", ".join(f"{k} ({c})" for k, c in ops.most_common(10)))
        try:
            conn2 = self.tt.connect(self.region)
            ours = {r[0].upper() for r in conn2.execute(
                "SELECT DISTINCT r.short_name FROM trips t JOIN routes r ON r.route_id = t.route_id") if r[0]}
            conn2.close()
        except Exception:
            ours = set()
        now = datetime.datetime.now(UTC)
        on_ours = [v for v in vehicles if v["line"] in ours or v["published_line"] in ours]
        fresh = [v for v in on_ours if v["recorded"] and (now - v["recorded"]).total_seconds() <= live.STALE_AFTER_S]
        lines.append(f"  Lines at your stops: {', '.join(sorted(ours)) or 'none'} — "
                     f"{len(on_ours)} vehicles on them, {len(fresh)} reporting in the last 5 minutes")
        lines.append(f"  Matched by journey: {stats['journey']}, by position: {stats['position']}, "
                     f"other journeys on our lines: {stats['untracked']}, unmatched: {stats['unmatched']}, "
                     f"other lines: {stats['no_line']}, stale: {stats['stale']}")
        delays = {m["vehicle"]: m["delay_s"] for m in matches.values()}
        for v in sorted(fresh, key=lambda x: (x["line"], x["vehicle_ref"])):
            aimed = v["origin_aimed"].astimezone(TZ).strftime("%H:%M") if v["origin_aimed"] else "--:--"
            result = v.get("result", "?")
            if v["vehicle_ref"] in delays and result in ("journey", "position"):
                result = f"matched by {result}, {delays[v['vehicle_ref']] / 60:+.1f} min"
            lines.append(f"    {v['line']} vehicle {v['vehicle_ref'] or '?'}: {v['origin_name'] or v['origin_ref']} "
                         f"{aimed} → {v['destination_name'] or v['destination_ref']}: {result}")
        self.logger.info("\n".join(lines))
        return True
