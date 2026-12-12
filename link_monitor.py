#!/usr/bin/env python3
"""
MRDT Link Monitor
=================

Polls every MikroTik radio on the rover <-> base station links over the RouterOS
API (900MHz, 2.4GHz and 5.8GHz, both ends), subscribes to the Nav board over
RoveComm for the rover's GPS position, logs everything to disk, and serves a
live dashboard with an offline satellite map on http://<this-computer>:6969.

Quick start (from the base station computer, 192.168.100.x):

    pip install -r requirements.txt
    python cache_tiles.py                 # once, while you still have internet
    python link_monitor.py --user admin --password '<radio password>'

Everything is written to ./logs/<session timestamp>/ :
    radio_summary.csv   one row per radio per poll, the important numbers +
                        rover GPS position, distance and bearing to the base station
    radio_raw.jsonl     every field every API command returned, every poll
    radio_config.jsonl  radio configuration snapshots (identity, firmware, channel, ...)
    gps.csv             every Nav GPS / compass / satellite packet
    rovecomm.jsonl      every RoveComm packet received (decoded with the manifest)
    events.log          link up/down, radio reachable/unreachable, errors
    session.json        the settings this session ran with
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import platform
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
log = logging.getLogger("link_monitor")

try:
    import librouteros
    from librouteros.exceptions import LibRouterosError, MultiTrapError, TrapError
    from librouteros.login import token as _legacy_token_login
except ImportError:  # pragma: no cover - reported at startup
    librouteros = None

# --------------------------------------------------------------------------------------
# Radio definitions
# --------------------------------------------------------------------------------------

# Used only if the RoveComm manifest can't be read. Mirrors manifest "NetworkDevices".
DEFAULT_RADIOS = [
    {"name": "Rover@10.0.0.3", "host": "10.0.0.3", "side": "rover", "link": "900MHz"},
    {"name": "Basestation@10.0.0.4", "host": "10.0.0.4", "side": "base", "link": "900MHz"},
    {"name": "Rover@10.0.0.11", "host": "10.0.0.11", "side": "rover", "link": "2.4GHz"},
    {"name": "Basestation@10.0.0.12", "host": "10.0.0.12", "side": "base", "link": "2.4GHz"},
    {"name": "Rover@10.0.0.19", "host": "10.0.0.19", "side": "rover", "link": "5.8GHz"},
    {"name": "Basestation@10.0.0.20", "host": "10.0.0.20", "side": "base", "link": "5.8GHz"},
]
LINK_ORDER = ["900MHz", "2.4GHz", "5GHz", "5.8GHz", "6GHz", "60GHz"]
_BAND_NAMES = {"900MHz": "900MHz", "2_4GHz": "2.4GHz", "2.4GHz": "2.4GHz", "5GHz": "5.8GHz", "5_8GHz": "5.8GHz", "5.8GHz": "5.8GHz"}


def radios_from_manifest(manifest_path: Path) -> list[dict]:
    """Build the radio list from the RoveComm manifest's NetworkDevices section."""
    data = json.loads(manifest_path.read_text())
    devices = data.get("NetworkDevices", {})
    radios = []
    for dev_name, dev in devices.items():
        m = re.match(r"^(Rover|Basestation)(.+?)(Rocket|Radio)?$", dev_name)
        if not m or m.group(2) not in _BAND_NAMES or "Ip" not in dev:
            continue
        link = _BAND_NAMES[m.group(2)]
        side = "rover" if m.group(1) == "Rover" else "base"
        # device name: one device can carry several bands (NetMetal ax = 2.4 + 5 GHz); rows are per band
        radios.append({"name": f"{m.group(1)}@{dev['Ip']}", "host": dev["Ip"], "side": side, "link": link})
    radios.sort(key=lambda r: (LINK_ORDER.index(r["link"]) if r["link"] in LINK_ORDER else 99, r["side"] != "rover"))
    return radios


def assign_peers(radios: list[dict]) -> None:
    by_link: dict[str, list[dict]] = {}
    for r in radios:
        by_link.setdefault(r["link"], []).append(r)
    for r in radios:
        others = [o for o in by_link[r["link"]] if o is not r]
        r.setdefault("peer", others[0]["host"] if others else None)
        r.setdefault("peer_name", others[0]["name"] if others else None)


# --------------------------------------------------------------------------------------
# RouterOS value parsing
# --------------------------------------------------------------------------------------

_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_RATE_RE = re.compile(r"([\d.]+)\s*([GMk]?)bps", re.I)
_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)(w|d|h|ms|us|m|s)")
_DUR_UNITS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6}


def num(v):
    """First number in a RouterOS value ("-62dBm@6Mbps" -> -62.0). None if absent."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = _NUM_RE.search(str(v))
    return float(m.group()) if m else None


def rate_mbps(v):
    """"130Mbps-20MHz/2S/SGI" -> 130.0, "1.3Gbps" -> 1300.0, "54" -> 54.0, 573500000 -> 573.5

    The v7 wifi package types tx-rate/rx-rate as plain numbers (bits per second); the older
    packages send text with a unit. No link runs at 100,000+ Mbps, so a big bare number is bps."""
    if v is None or isinstance(v, bool):
        return None
    m = _RATE_RE.search(str(v))
    if not m:
        n = num(v)
        return n / 1e6 if n is not None and n >= 100_000 else n
    scale = {"g": 1000.0, "m": 1.0, "k": 0.001, "": 1e-6}[m.group(2).lower()]
    return float(m.group(1)) * scale


def pair(v):
    """"123,456" -> (123, 456). RouterOS reports (sent, received) like this."""
    if v is None:
        return (None, None)
    if isinstance(v, (int, float)):
        return (float(v), None)
    parts = str(v).split(",")
    a = num(parts[0]) if parts else None
    b = num(parts[1]) if len(parts) > 1 else None
    return (a, b)


def duration_s(v):
    """RouterOS durations: "1w2d3h4m5s", "1d02:03:04", "00:00:01.5", "1ms234us", "534us" -> seconds."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    total = 0.0
    if ":" in s:
        day_part, _, clock = s.rpartition("d") if "d" in s else ("", "", s)
        if day_part:
            total += sum(float(n) * _DUR_UNITS[u] for n, u in _DUR_RE.findall(day_part + "d"))
        hms = [float(x) for x in clock.split(":")]
        while len(hms) < 3:
            hms.insert(0, 0.0)
        return total + hms[0] * 3600 + hms[1] * 60 + hms[2]
    found = _DUR_RE.findall(s)
    if not found:
        return num(s)
    return sum(float(n) * _DUR_UNITS[u] for n, u in found)


def finite(v):
    """v as a float, or None if it is missing, NaN or infinite (browsers can't parse NaN in JSON)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def first(rows):
    return rows[0] if rows else {}


# --------------------------------------------------------------------------------------
# Geo helpers
# --------------------------------------------------------------------------------------


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def bearing_deg(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def now_iso(t=None):
    return datetime.fromtimestamp(time.time() if t is None else t, tz=timezone.utc).astimezone().isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------------------
# Host -> radio ICMP ping
# --------------------------------------------------------------------------------------

_PING_TIME_RE = re.compile(r"time[=<]\s*([\d.]+)\s*ms", re.I)


def host_ping(host: str, timeout_s: float = 1.0):
    """One ICMP echo from this computer to host. Returns RTT in ms, or None if lost."""
    system = platform.system()
    if system == "Windows":
        cmd = ["ping", "-n", "1", "-w", str(int(timeout_s * 1000)), host]
    elif system == "Darwin":
        cmd = ["ping", "-c", "1", "-W", str(int(timeout_s * 1000)), host]
    else:
        cmd = ["ping", "-c", "1", "-W", str(max(1, int(math.ceil(timeout_s)))), host]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s + 2,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = _PING_TIME_RE.search(out.stdout)
    if out.returncode == 0 and m:
        return float(m.group(1))
    if out.returncode == 0 and "time<1ms" in out.stdout:
        return 0.5
    return None


# --------------------------------------------------------------------------------------
# Session logging
# --------------------------------------------------------------------------------------

SUMMARY_FIELDS = [
    # timing / identity
    "time", "epoch", "cycle", "radio", "link", "side", "device", "iface", "host", "identity",
    "reachable", "api_rtt_ms", "poll_ms", "host_ping_ms", "peer_ping_avg_ms", "peer_ping_max_ms", "peer_ping_loss_pct",
    # link state
    "status", "registered", "reg_count", "peer_mac", "reg_uptime_s", "last_activity_s",
    # signal
    "rssi_dbm", "rssi_ch0_dbm", "rssi_ch1_dbm", "rssi_ch2_dbm", "tx_rssi_dbm", "snr_db", "noise_floor_dbm",
    "tx_ccq_pct", "rx_ccq_pct", "overall_tx_ccq_pct",
    # rates / throughput
    "tx_rate_mbps", "rx_rate_mbps", "p_throughput_mbps",
    "wl_rx_mbps", "wl_tx_mbps", "wl_rx_pps", "wl_tx_pps", "mon_rx_mbps", "mon_tx_mbps",
    "eth_rx_mbps", "eth_tx_mbps", "eth_rate",
    # drops / errors (counts during this poll interval)
    "tx_retry_pct", "wl_rx_drop", "wl_tx_drop", "wl_tx_queue_drop", "wl_rx_error", "wl_tx_error", "wl_link_downs",
    "mon_rx_drops_ps", "mon_tx_drops_ps", "mon_tx_queue_drops_ps",
    # radio config / health
    "frequency_mhz", "channel_width", "band", "mode", "ssid", "tx_power_dbm", "distance",
    "cpu_load_pct", "free_mem_mb", "temperature_c", "voltage_v", "board_uptime_s", "routeros",
    # rover position
    "rover_lat", "rover_lon", "rover_alt_m", "gps_hacc_m", "gps_vacc_m", "gps_fix", "gps_diff", "gps_sats",
    "rover_heading_deg", "gps_age_s", "dist_to_base_m", "bearing_from_base_deg", "antenna_heading_deg",
    "errors",
]

GPS_FIELDS = ["time", "epoch", "packet", "lat", "lon", "alt_m", "hacc_m", "vacc_m", "heading_acc_deg",
              "fix_type", "differential", "heading_deg", "satellites", "source_ip"]


class SessionLog:
    def __init__(self, directory: Path):
        self.on_error = None  # callback(text), set once the dashboard exists
        self.failing = False
        self.write_errors = 0
        self._last_report = 0.0
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self._summary_f = open(self.dir / "radio_summary.csv", "w", newline="", encoding="utf-8")
        self._summary = csv.DictWriter(self._summary_f, SUMMARY_FIELDS, extrasaction="ignore")
        self._summary.writeheader()
        self._gps_f = open(self.dir / "gps.csv", "w", newline="", encoding="utf-8")
        self._gps = csv.DictWriter(self._gps_f, GPS_FIELDS, extrasaction="ignore")
        self._gps.writeheader()
        self._raw = open(self.dir / "radio_raw.jsonl", "a", encoding="utf-8")
        self._config = open(self.dir / "radio_config.jsonl", "a", encoding="utf-8")
        self._rc = open(self.dir / "rovecomm.jsonl", "a", encoding="utf-8")
        handler = logging.FileHandler(self.dir / "events.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
        self._last_flush = 0.0

    def _maybe_flush(self, force=False):
        # Flush at most every 0.5 s so a power cut in the field loses almost nothing.
        now = time.monotonic()
        if force or now - self._last_flush > 0.5:
            for f in (self._summary_f, self._gps_f, self._raw, self._config, self._rc):
                f.flush()
            self._last_flush = now

    def _write(self, action, force_flush=False):
        """Run one write. A full or failing disk is reported and retried on the next sample; it
        must never end the thread that is logging."""
        try:
            with self.lock:
                action()
                self._maybe_flush(force_flush)
            self.failing = False
        except Exception as e:
            self.failing = True
            self.write_errors += 1
            now = time.monotonic()
            if self.on_error and now - self._last_report > 10:
                self._last_report = now
                self.on_error(f"LOG WRITE FAILED: {type(e).__name__}: {e} - data is being lost, check the disk")

    def radio_raw(self, raw: dict):
        self._write(lambda: self._raw.write(json.dumps(raw, default=str, separators=(",", ":")) + "\n"))

    def radio_summary(self, summary: dict):
        self._write(lambda: self._summary.writerow(summary))

    def config(self, record: dict):
        self._write(lambda: self._config.write(json.dumps(record, default=str, separators=(",", ":")) + "\n"), True)

    def gps(self, row: dict):
        self._write(lambda: self._gps.writerow(row))

    def rovecomm(self, record: dict):
        self._write(lambda: self._rc.write(json.dumps(record, default=str, separators=(",", ":")) + "\n"))

    def sync(self):
        """Push flushed data to the physical disk so a power cut loses only the last few seconds."""
        for f in (self._summary_f, self._gps_f, self._raw, self._config, self._rc):
            try:
                os.fsync(f.fileno())
            except (OSError, ValueError):
                pass

    def write_json(self, name: str, obj):
        with self.lock:
            (self.dir / name).write_text(json.dumps(obj, indent=2, default=str))

    def close(self):
        with self.lock:
            for f in (self._summary_f, self._gps_f, self._raw, self._config, self._rc):
                try:
                    f.close()  # flushes
                except OSError as e:
                    log.error("closing %s: %s", f.name, e)


# --------------------------------------------------------------------------------------
# Shared state + live event fan-out for the web UI
# --------------------------------------------------------------------------------------


class Hub:
    def __init__(self, devices, history_s=3600, poll_interval=1.0):
        self.lock = threading.Lock()
        self.devices = devices
        self.device_bands: dict[str, list[str]] = {}  # device name -> bands it reported
        self.group_bands: dict[str, list[str]] = {}  # link group -> bands on either end
        self.health: dict = {}
        radios = self._band_entries()
        self.radios = radios
        self.latest: dict[str, dict] = {}
        self.history = deque(maxlen=max(100, int(history_s / max(poll_interval, 0.1)) * max(1, len(radios))))
        self.events = deque(maxlen=300)
        self.gps: dict = {}
        self.track: list[dict] = []
        self.base: dict | None = None
        self.antenna_heading: float | None = None
        self.rovecomm_status = {"state": "disabled", "last_packet": None}
        self.started = time.time()
        self.log_dir = ""
        self._subs: list[queue.Queue] = []
        self._last_gps_pub = 0.0

    # --- subscriptions (Server-Sent Events) ---
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self.lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, kind: str, payload):
        msg = f"event: {kind}\ndata: {json.dumps(payload, default=str, separators=(',', ':'))}\n\n".encode()
        with self.lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                self.unsubscribe(q)

    # --- radio list: one entry per device per band (NetMetal ax = 2.4 GHz + 5 GHz) ---
    def _band_entries(self):
        out = []
        for d in self.devices:
            for b in self.group_bands.get(d["link"]) or [d["link"]]:
                out.append({"name": band_radio_name(d, b), "link": b, "side": d["side"], "host": d["host"], "device": d["name"]})
        order = {b: i for i, b in enumerate(LINK_ORDER)}
        out.sort(key=lambda e: (order.get(e["link"], 99), e["link"], e["side"] != "rover"))
        return out

    def set_device_bands(self, device: dict, bands: list[str]):
        with self.lock:
            if self.device_bands.get(device["name"]) == bands:
                return
            self.device_bands[device["name"]] = list(bands)
            self.group_bands = {}
            for d in self.devices:
                group = self.group_bands.setdefault(d["link"], [])
                group += [b for b in self.device_bands.get(d["name"], []) if b not in group]
            self.radios = self._band_entries()
            names = {r["name"] for r in self.radios}
            self.latest = {k: v for k, v in self.latest.items() if k in names}
            radios = list(self.radios)
        self.publish("radios", radios)

    # --- state updates ---
    def update_radio(self, summary: dict):
        with self.lock:
            self.latest[summary["radio"]] = summary
            self.history.append(summary)
        self.publish("radio", summary)

    def event(self, level: str, text: str):
        rec = {"t": time.time(), "level": level, "text": text}
        with self.lock:
            self.events.append(rec)
        getattr(log, level if level in ("info", "warning", "error") else "info")(text)
        self.publish("event", rec)

    def gps_snapshot(self) -> dict:
        with self.lock:
            g = dict(self.gps)
            base = dict(self.base) if self.base else None
            ant = self.antenna_heading
        out = {}
        if g.get("lat") is not None:
            out.update({
                "rover_lat": g["lat"], "rover_lon": g["lon"], "rover_alt_m": g.get("alt_m"),
                "gps_hacc_m": g.get("hacc_m"), "gps_vacc_m": g.get("vacc_m"), "gps_fix": g.get("fix_type"),
                "gps_diff": g.get("differential"), "gps_age_s": round(time.time() - g["epoch"], 2),
            })
            if base:
                out["dist_to_base_m"] = round(haversine_m(base["lat"], base["lon"], g["lat"], g["lon"]), 2)
                out["bearing_from_base_deg"] = round(bearing_deg(base["lat"], base["lon"], g["lat"], g["lon"]), 1)
        if g.get("satellites") is not None:
            out["gps_sats"] = g["satellites"]
        if g.get("heading_deg") is not None:
            out["rover_heading_deg"] = g["heading_deg"]
        if ant is not None:
            out["antenna_heading_deg"] = ant
        return out

    def update_gps(self, fields: dict, track_min_dist_m=0.5, track_min_dt=1.0):
        with self.lock:
            prev = dict(self.gps)
            self.gps.update(fields)
            g = dict(self.gps)
            self.rovecomm_status["last_packet"] = time.time()
            add_point = False
            # ublox fix types: 0 = no fix, 5 = time only -> don't draw those on the track
            if "lat" in fields and g.get("lat") is not None and g.get("fix_type") not in (0, 5):
                last = self.track[-1] if self.track else None
                if last is None:
                    add_point = True
                else:
                    moved = haversine_m(last["lat"], last["lon"], g["lat"], g["lon"])
                    add_point = moved >= track_min_dist_m or (g["epoch"] - last["t"]) >= track_min_dt
            if add_point:
                pt = {"t": g["epoch"], "lat": g["lat"], "lon": g["lon"], "hacc": g.get("hacc_m"),
                      "r": {n: s.get("rssi_dbm") for n, s in self.latest.items()},
                      "tp": {n: _sum_or_none(s.get("wl_rx_mbps"), s.get("wl_tx_mbps")) for n, s in self.latest.items()}}
                self.track.append(pt)
        now = time.time()
        if now - self._last_gps_pub >= 0.2:  # cap UI updates at 5 Hz
            self._last_gps_pub = now
            self.publish("gps", g)
        if add_point:
            self.publish("track", pt)

    def set_base(self, lat, lon, source="ui"):
        with self.lock:
            self.base = {"lat": float(lat), "lon": float(lon), "source": source, "set_at": time.time()}
            b = dict(self.base)
        self.publish("base", b)
        return b

    def state(self):
        with self.lock:
            return {
                "radios": self.radios,
                "latest": self.latest,
                "gps": self.gps,
                "base": self.base,
                "antenna_heading": self.antenna_heading,
                "rovecomm": self.rovecomm_status,
                "health": self.health,
                "events": list(self.events)[-100:],
                "started": self.started,
                "log_dir": self.log_dir,
                "now": time.time(),
            }


def _sum_or_none(a, b):
    if a is None and b is None:
        return None
    return round((a or 0) + (b or 0), 3)


# --------------------------------------------------------------------------------------
# RouterOS API poller (one thread per radio)
# --------------------------------------------------------------------------------------


class ConnectionLost(Exception):
    pass


def _routeros_login(api, username, password):
    """Post-6.43 plain login, falling back to the old challenge/response method."""
    resp = tuple(api("/login", **{"name": username, "password": password}))
    if resp and "ret" in resp[0]:
        _legacy_token_login(api, username, password)


COUNTER_KEYS = ["rx-byte", "tx-byte", "rx-packet", "tx-packet", "rx-drop", "tx-drop", "tx-queue-drop",
                "rx-error", "tx-error", "link-downs"]


class RadioPoller(threading.Thread):
    def __init__(self, radio: dict, args, hub: Hub, slog: SessionLog, stop: threading.Event):
        super().__init__(name=f"poll-{radio['name']}", daemon=True)
        self.radio = radio
        self.args = args
        self.hub = hub
        self.slog = slog
        self.stop = stop
        self.api = None
        self.unsupported: set[str] = set()
        self.variant: dict[str, tuple] = {}
        self.cfg: dict = {}
        self.last_discovery = 0.0
        self.prev_counters: dict[str, tuple[float, dict]] = {}
        self.prev_frames: dict[str, tuple] = {}
        self.was_reachable = None
        self.was_registered: dict[str, bool] = {}
        self.pending: dict[str, tuple] = {}
        self.flaps: dict[str, int] = {}
        self.fail_count = 0
        self.last_failure_event = -1e9

    # --- connection management ---
    def connect(self):
        r = self.radio
        self.api = librouteros.connect(
            host=r["host"], username=r.get("user", self.args.user), password=r.get("password", self.args.password),
            port=int(r.get("port", self.args.api_port)), timeout=self.args.api_timeout,
            login_method=_routeros_login, encoding="latin-1",
        )
        self.unsupported.clear()
        self.variant.clear()
        self.last_discovery = 0.0

    def disconnect(self):
        if self.api is not None:
            try:
                self.api.close()
            except Exception:
                pass
        self.api = None

    def cmd(self, path: str, *words: str, errors: list, alt_words: tuple | None = None):
        """Run one API command. Traps (unsupported command/argument) are recorded and
        return None; socket/protocol failures raise ConnectionLost."""
        if path in self.unsupported:
            return None
        if path in self.variant:
            words = self.variant[path]
        try:
            return list(self.api.rawCmd(path, *words))
        except (TrapError, MultiTrapError) as e:
            msg = str(e)
            if alt_words is not None and path not in self.variant:
                self.variant[path] = alt_words
                return self.cmd(path, *alt_words, errors=errors)
            if re.search(r"no such command|bad command", msg, re.I):
                self.unsupported.add(path)  # e.g. /interface/wifi on a v6 radio: expected, not an error
            else:
                errors.append(f"{path}: {msg}")
            return None
        except (OSError, LibRouterosError, EOFError, ValueError) as e:
            raise ConnectionLost(f"{path}: {type(e).__name__}: {e}") from e

    # --- discovery (identity, firmware, wireless config) ---
    def discover(self, errors):
        ident = first(self.cmd("/system/identity/print", errors=errors))
        res = first(self.cmd("/system/resource/print", errors=errors))
        rb = first(self.cmd("/system/routerboard/print", errors=errors))
        ifaces = self.cmd("/interface/print", errors=errors) or []
        wireless = self.cmd("/interface/wireless/print", errors=errors)
        wifi = None if wireless else self.cmd("/interface/wifi/print", errors=errors)
        wifi_radios = self.cmd("/interface/wifi/radio/print", errors=errors) if wifi else None
        w60g = None if (wireless or wifi) else self.cmd("/interface/w60g/print", errors=errors)
        addrs = self.cmd("/ip/address/print", errors=errors)
        routes = self.cmd("/ip/route/print", errors=errors)

        kind, wl_rows = None, []
        for k, rows in (("wireless", wireless), ("wifi", wifi), ("w60g", w60g)):
            if rows:
                kind, wl_rows = k, [x for x in rows if not x.get("disabled")] or rows
                break
        if kind is None:  # fall back to interface types
            wl_rows = [i for i in ifaces if str(i.get("type", "")).startswith(("wlan", "wifi", "w60g"))]
            kind = "wireless" if wl_rows else None

        # One entry per radio interface. A NetMetal ax has two: 5 GHz and 2.4 GHz.
        wl = []
        for row in wl_rows:
            if not row.get("name"):
                continue
            freq = num(row.get("frequency") or row.get("channel.frequency"))
            band = row.get("band") or row.get("channel.band")
            label = band_label(band, freq, kind)
            if label is None and kind == "wifi":
                # Band not set in the config (common on the station side): ask the hardware.
                mon = first(self.cmd("/interface/wifi/monitor", "=numbers=" + row["name"], "=once=", errors=errors))
                label = band_label(None, num(mon.get("channel")), kind)
                if label is None:
                    label = radio_hw_band(row, wifi_radios)
            # Never guess a band: an unknown one is shown under its interface name until it's known.
            known = label is not None or len(wl_rows) == 1
            wl.append({
                "name": row["name"],
                "band_label": label or (self.radio["link"] if len(wl_rows) == 1 else row["name"]),
                "band_known": known,
                "frequency_mhz": freq,
                "channel_width": row.get("channel-width") or row.get("channel.width"),
                "band": band,
                "mode": row.get("mode") or row.get("configuration.mode"),
                "ssid": row.get("ssid") or row.get("configuration.ssid"),
                "tx_power_dbm": num(row.get("tx-power") or row.get("channel.tx-power") or row.get("configuration.tx-power")),
            })
        # two interfaces on the same band (e.g. virtual APs): keep labels unique
        seen = {}
        for w in wl:
            seen[w["band_label"]] = seen.get(w["band_label"], 0) + 1
            if seen[w["band_label"]] > 1:
                w["band_label"] = f'{w["band_label"]}-{w["name"]}'

        self.cfg = {
            "identity": ident.get("name"),
            "board": res.get("board-name"), "routeros": res.get("version"), "arch": res.get("architecture-name"),
            "firmware": rb.get("current-firmware"), "serial": rb.get("serial-number"), "model": rb.get("model"),
            "kind": kind, "wlans": [w["name"] for w in wl], "wl": wl,
            "ethers": [i.get("name") for i in ifaces if i.get("type") == "ether"],
        }
        if wl:
            self.hub.set_device_bands(self.radio, [w["band_label"] for w in wl])
        self.slog.config({
            "time": now_iso(), "epoch": time.time(), "radio": self.radio["name"], "host": self.radio["host"],
            "summary": self.cfg, "identity": ident, "resource": res, "routerboard": rb, "interfaces": ifaces,
            "wireless": wl_rows, "wifi_radios": wifi_radios, "ip_addresses": addrs, "routes": routes,
        })
        self.last_discovery = time.time()

    # --- one poll ---
    def collect(self, raw: dict, cycle: int):
        errors = raw["errors"]
        if time.time() - self.last_discovery > self.args.rediscover_s:
            self.discover(errors)
        raw["config"] = self.cfg

        t = time.perf_counter()
        self.cmd("/system/identity/print", errors=errors)
        raw["api_rtt_ms"] = round((time.perf_counter() - t) * 1000, 2)

        raw["resource"] = first(self.cmd("/system/resource/print", errors=errors))
        raw["health"] = self.cmd("/system/health/print", errors=errors)
        raw["interfaces"] = self.cmd("/interface/print", "=stats=", errors=errors, alt_words=())
        raw["interfaces_epoch"] = time.time()

        running = [i["name"] for i in (raw["interfaces"] or []) if i.get("running") and i.get("type") not in ("loopback",)]
        if running:
            raw["traffic"] = self.cmd("/interface/monitor-traffic", "=interface=" + ",".join(running[:12]), "=once=", errors=errors)

        kind, wlans = self.cfg.get("kind"), self.cfg.get("wlans") or []
        if kind == "wireless":
            raw["registration"] = self.cmd("/interface/wireless/registration-table/print", "=stats=", errors=errors, alt_words=())
            raw["monitor"] = {w: first(self.cmd("/interface/wireless/monitor", "=numbers=" + w, "=once=", errors=errors)) for w in wlans}
        elif kind == "wifi":
            raw["registration"] = self.cmd("/interface/wifi/registration-table/print", "=stats=", errors=errors, alt_words=())
            raw["monitor"] = {w: first(self.cmd("/interface/wifi/monitor", "=numbers=" + w, "=once=", errors=errors)) for w in wlans}
            if any(not w["band_known"] and raw["monitor"][w["name"]].get("channel") for w in self.cfg["wl"]):
                self.last_discovery = 0.0  # it just came up on a channel: re-read and label it next poll
        elif kind == "w60g":
            raw["monitor"] = {w: first(self.cmd("/interface/w60g/monitor", "=numbers=" + w, "=once=", errors=errors)) for w in wlans}
            raw["registration"] = self.cmd("/interface/w60g/station/print", errors=errors)

        if cycle % 10 == 0:
            raw["ethernet"] = [first(self.cmd("/interface/ethernet/monitor", "=numbers=" + e, "=once=", errors=errors))
                               for e in (self.cfg.get("ethers") or [])[:2]]
        if cycle % 30 == 0:
            raw["clock"] = first(self.cmd("/system/clock/print", errors=errors))

        if self.radio.get("peer") and self.args.peer_ping_count > 0:
            peer_words = ("=address=" + self.radio["peer"], f"=count={self.args.peer_ping_count}")
            # RouterOS counts a reply slower than the interval as lost, so this is also the reply timeout.
            raw["peer_ping"] = self.cmd("/ping", *peer_words, f"=interval={self.args.peer_ping_interval_ms}ms",
                                        errors=errors, alt_words=peer_words)

    def poll(self, boundary: float, cycle: int) -> dict:
        r = self.radio
        raw = {"time": now_iso(boundary), "epoch": round(boundary, 3), "cycle": cycle, "device": r["name"],
               "host": r["host"], "group": r["link"], "side": r["side"], "reachable": False, "errors": []}
        ping_result = {}
        pinger = None
        if not self.args.no_host_ping:
            pinger = threading.Thread(target=lambda: ping_result.update(ms=host_ping(r["host"], self.args.ping_timeout)), daemon=True)
            pinger.start()
        t0 = time.perf_counter()
        try:
            if self.api is None:
                self.connect()
                self.hub.event("info", f"{r['name']}: API connected")
            self.collect(raw, cycle)
            raw["reachable"] = True
            self.fail_count = 0
        except ConnectionLost as e:
            raw["errors"].append(str(e))
            self.disconnect()
        except (OSError, LibRouterosError, EOFError, ValueError) as e:
            raw["errors"].append(f"connect: {type(e).__name__}: {e}")
            self.disconnect()
        except Exception as e:  # never let one weird reply kill the poller
            log.exception("poll error on %s", r["name"])
            raw["errors"].append(f"internal: {type(e).__name__}: {e}")
            self.disconnect()
        raw["poll_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if pinger:
            pinger.join(self.args.ping_timeout + 2.5)
            raw["host_ping_ms"] = ping_result.get("ms")
        return raw

    def run(self):
        interval = self.args.interval
        while not self.stop.is_set():
            boundary = (math.floor(time.time() / interval) + 1) * interval
            if self.stop.wait(max(0.0, boundary - time.time())):
                break
            cycle = int(round(boundary / interval))
            try:
                self.step(boundary, cycle)
            except Exception as e:  # one bad sample must never end logging for this radio
                log.exception("sample failed on %s", self.radio["name"])
                now = time.monotonic()
                if now - self.last_failure_event > 10:
                    self.last_failure_event = now
                    self.hub.event("error", f"{self.radio['name']}: sample failed, continuing - {type(e).__name__}: {e}")

    def step(self, boundary: float, cycle: int):
        raw = self.poll(boundary, cycle)
        self.slog.radio_raw(raw)
        gps = self.hub.gps_snapshot()
        summaries = summarize(self, raw)
        for summary in summaries:
            summary.update(gps)
            self.slog.radio_summary(summary)
            self.hub.update_radio(summary)
        self.track_transitions(raw, summaries)
        if not raw["reachable"]:
            self.fail_count += 1

    def track_transitions(self, raw, summaries):
        name = self.radio["name"]
        if raw["reachable"] != self.was_reachable:
            if self.was_reachable is not None or not raw["reachable"]:
                self.hub.event("info" if raw["reachable"] else "warning",
                               f"{name}: API {'reachable' if raw['reachable'] else 'UNREACHABLE'}"
                               + ("" if raw["reachable"] else f" - {'; '.join(raw['errors'])[:160]}"))
            self.was_reachable = raw["reachable"]
        if not raw["reachable"]:
            return
        # Link up/down events are debounced (state must hold --event-debounce polls) so a link
        # flapping at the edge of range doesn't flood the event list. Every poll is still in the CSV.
        for s in summaries:
            band, reg = s["link"], s.get("registered")
            if reg is None:
                continue
            prev = self.was_registered.get(band)
            cand, count = self.pending.get(band, (None, 0))
            count = count + 1 if cand == reg else 1
            self.pending[band] = (reg, count)
            if reg != prev and (count >= self.args.event_debounce or prev is None):
                flaps = self.flaps.pop(band, 0)
                if prev is not None or not reg:
                    extra = f", {flaps} brief drop(s) before this" if flaps else ""
                    self.hub.event("info" if reg else "warning",
                                   f"{band} link {'UP' if reg else 'DOWN'} (seen from {name} {s.get('iface') or ''}{extra})")
                self.was_registered[band] = reg
            elif reg != prev and count == 1 and prev is True:
                self.flaps[band] = self.flaps.get(band, 0) + 1


def band_label(band, freq, kind=None):
    """Human band name for a radio interface, or None if unknown. Every 5 GHz channel is "5.8GHz" so
    both ends always get the same name; the exact channel is in frequency_mhz."""
    b = str(band or "").lower()
    if kind == "w60g" or b.startswith("60"):
        return "60GHz"
    if b.startswith("2ghz") or (freq and 2000 <= freq < 3000):
        return "2.4GHz"
    if b.startswith("6ghz") or (freq and 5925 <= freq < 7200):
        return "6GHz"
    if b.startswith("5ghz") or (freq and 4900 <= freq < 5925):
        return "5.8GHz"
    if freq and 800 <= freq < 1000:
        return "900MHz"
    return None


def radio_hw_band(iface: dict, wifi_radios) -> str | None:
    """Band from /interface/wifi/radio, when the radio behind this interface supports only one."""
    for radio in wifi_radios or []:
        if radio.get("interface") == iface["name"] or (
                radio.get("radio-mac") and radio.get("radio-mac") == iface.get("radio-mac")):
            labels = {band_label(x.strip(), None) for x in str(radio.get("bands") or "").split(",")} - {None}
            if len(labels) == 1:
                return labels.pop()
    return None


def band_radio_name(device: dict, band: str) -> str:
    return ("Rover" if device["side"] == "rover" else "Basestation") + band


def _health_value(health_rows, *names):
    """System health: v6 returns one row with named keys, v7 returns {name, value} rows."""
    if not health_rows:
        return None
    for row in health_rows:
        for n in names:
            if n in row:
                return num(row[n])
            if row.get("name") == n:
                return num(row.get("value"))
    return None


def summarize(poller: RadioPoller, raw: dict) -> list[dict]:
    """Turn one poll of a device into one summary row per radio interface (band)."""
    r = poller.radio
    cfg = raw.get("config") or poller.cfg or {}
    common = {k: raw.get(k) for k in ("time", "epoch", "cycle", "host", "side", "reachable", "api_rtt_ms", "poll_ms", "host_ping_ms")}
    common["device"] = r["name"]
    common["errors"] = "; ".join(raw.get("errors", []))[:500]
    common["identity"] = cfg.get("identity")
    common["routeros"] = cfg.get("routeros")
    wl_cfgs = cfg.get("wl") or []

    def row(band, extra=None):
        out = dict(common)
        out["link"] = band
        out["radio"] = band_radio_name(r, band)
        out.update(extra or {})
        return out

    if not raw.get("reachable"):
        poller.prev_counters.clear()
        poller.prev_frames.clear()
        bands = poller.hub.group_bands.get(r["link"]) or [w["band_label"] for w in wl_cfgs] or [r["link"]]
        return [row(b) for b in bands]

    # --- device-level values (same on every band row) ---
    res = raw.get("resource") or {}
    common["cpu_load_pct"] = num(res.get("cpu-load"))
    fm = num(res.get("free-memory"))
    common["free_mem_mb"] = round(fm / 1048576, 2) if fm is not None else None
    common["board_uptime_s"] = duration_s(res.get("uptime"))
    common["temperature_c"] = _health_value(raw.get("health"), "temperature", "cpu-temperature", "board-temperature1")
    common["voltage_v"] = _health_value(raw.get("health"), "voltage", "psu-voltage")

    pp = raw.get("peer_ping")
    if pp:
        last = pp[-1]
        sent, recv = num(last.get("sent")), num(last.get("received"))
        if sent:
            common["peer_ping_loss_pct"] = round((1 - (recv or 0) / sent) * 100, 1)
        elif last.get("packet-loss") is not None:
            common["peer_ping_loss_pct"] = num(last.get("packet-loss"))
        avg, mx = duration_s(last.get("avg-rtt")), duration_s(last.get("max-rtt"))
        if avg is None:
            times = [t for t in (duration_s(x.get("time")) for x in pp if x.get("time")) if t is not None]
            avg = sum(times) / len(times) if times else None
            mx = max(times) if times else None
        if recv is None or recv > 0:
            common["peer_ping_avg_ms"] = round(avg * 1000, 3) if avg is not None else None
            common["peer_ping_max_ms"] = round(mx * 1000, 3) if mx is not None else None

    eth = [e for e in (raw.get("ethernet") or []) if e]
    if eth:
        common["eth_rate"] = eth[0].get("rate")

    # interface counter deltas -> throughput / drops, per interface
    now = raw.get("interfaces_epoch") or raw["epoch"]
    deltas = {}
    for iface in raw.get("interfaces") or []:
        name = iface.get("name")
        counters = {k: num(iface.get(k)) for k in COUNTER_KEYS}
        prev = poller.prev_counters.get(name)
        poller.prev_counters[name] = (now, counters)
        if not prev or now <= prev[0]:
            continue
        dt = now - prev[0]
        d = {k: (counters[k] - prev[1][k]) if counters[k] is not None and prev[1][k] is not None else None for k in COUNTER_KEYS}
        if any(v is not None and v < 0 for v in d.values()):  # counters reset (reboot)
            continue
        deltas[name] = (dt, d)
    ethers = cfg.get("ethers") or []
    if ethers and ethers[0] in deltas:
        dt, d = deltas[ethers[0]]
        common["eth_rx_mbps"] = round(d["rx-byte"] * 8 / dt / 1e6, 4) if d["rx-byte"] is not None else None
        common["eth_tx_mbps"] = round(d["tx-byte"] * 8 / dt / 1e6, 4) if d["tx-byte"] is not None else None
    traffic = {t.get("name"): t for t in (raw.get("traffic") or [])}

    if not wl_cfgs:
        return [row(r["link"])]

    reg_all = raw.get("registration") or []
    monitors = raw.get("monitor") or {}
    out = []
    for w in wl_cfgs:
        iface = w["name"]
        s = row(w["band_label"], {"iface": iface})
        for k in ("frequency_mhz", "channel_width", "band", "mode", "ssid", "tx_power_dbm"):
            s[k] = w.get(k)
        mon = monitors.get(iface) or {}
        regs = [x for x in reg_all if x.get("interface") in (iface, None)] if len(wl_cfgs) > 1 else reg_all
        reg = regs[0] if regs else {}

        s["reg_count"] = len(regs)
        if cfg.get("kind") == "w60g":
            s["registered"] = bool(mon.get("connected")) if mon else None
        else:
            s["registered"] = len(regs) > 0
        s["status"] = mon.get("status") or mon.get("state") or ("connected" if s["registered"] else "not registered")
        s["peer_mac"] = reg.get("mac-address")
        s["reg_uptime_s"] = duration_s(reg.get("uptime"))
        s["last_activity_s"] = duration_s(reg.get("last-activity"))
        s["rssi_dbm"] = num(reg.get("signal-strength") or reg.get("signal") or mon.get("signal-strength") or mon.get("rssi") or mon.get("signal"))
        for ch in (0, 1, 2):
            s[f"rssi_ch{ch}_dbm"] = num(reg.get(f"signal-strength-ch{ch}") or reg.get(f"signal-ch{ch}") or reg.get(f"signal.ch{ch}"))
        s["tx_rssi_dbm"] = num(reg.get("tx-signal-strength") or mon.get("tx-signal-strength"))
        s["snr_db"] = num(reg.get("signal-to-noise") or mon.get("signal-to-noise"))
        s["noise_floor_dbm"] = num(mon.get("noise-floor") or reg.get("noise-floor"))
        s["tx_ccq_pct"] = num(reg.get("tx-ccq") or mon.get("tx-ccq"))
        s["rx_ccq_pct"] = num(reg.get("rx-ccq"))
        s["overall_tx_ccq_pct"] = num(mon.get("overall-tx-ccq"))
        s["tx_rate_mbps"] = rate_mbps(reg.get("tx-rate") or mon.get("tx-rate") or mon.get("tx-phy-rate"))
        s["rx_rate_mbps"] = rate_mbps(reg.get("rx-rate") or mon.get("rx-rate"))
        pt = num(reg.get("p-throughput"))
        s["p_throughput_mbps"] = round(pt / 1000, 3) if pt is not None else None
        s["distance"] = reg.get("distance") or mon.get("distance") or mon.get("current-distance")
        if mon.get("frequency") or mon.get("channel"):
            s["frequency_mhz"] = num(mon.get("frequency") or mon.get("channel"))
        if mon.get("tx-power") is not None:
            s["tx_power_dbm"] = num(mon.get("tx-power"))

        # TX retry % from hw-frames (incl. retransmissions) vs frames, between polls
        frames_tx, _ = pair(reg.get("frames"))
        hw_tx, _ = pair(reg.get("hw-frames"))
        if frames_tx is not None and hw_tx is not None:
            pf = poller.prev_frames.get(iface)
            if pf and reg.get("mac-address") == pf[2]:
                dfr, dhw = frames_tx - pf[0], hw_tx - pf[1]
                if dhw > 0 and dfr >= 0:
                    s["tx_retry_pct"] = round(max(0.0, (dhw - dfr) / dhw * 100), 2)
            poller.prev_frames[iface] = (frames_tx, hw_tx, reg.get("mac-address"))

        if iface in deltas:
            dt, d = deltas[iface]
            s["wl_rx_mbps"] = round(d["rx-byte"] * 8 / dt / 1e6, 4) if d["rx-byte"] is not None else None
            s["wl_tx_mbps"] = round(d["tx-byte"] * 8 / dt / 1e6, 4) if d["tx-byte"] is not None else None
            s["wl_rx_pps"] = round(d["rx-packet"] / dt, 1) if d["rx-packet"] is not None else None
            s["wl_tx_pps"] = round(d["tx-packet"] / dt, 1) if d["tx-packet"] is not None else None
            s["wl_rx_drop"], s["wl_tx_drop"], s["wl_tx_queue_drop"] = d["rx-drop"], d["tx-drop"], d["tx-queue-drop"]
            s["wl_rx_error"], s["wl_tx_error"], s["wl_link_downs"] = d["rx-error"], d["tx-error"], d["link-downs"]
        tr = traffic.get(iface)
        if tr:
            for key, src in (("mon_rx_mbps", "rx-bits-per-second"), ("mon_tx_mbps", "tx-bits-per-second")):
                v = num(tr.get(src))
                s[key] = round(v / 1e6, 4) if v is not None else None
            s["mon_rx_drops_ps"] = num(tr.get("rx-drops-per-second"))
            s["mon_tx_drops_ps"] = num(tr.get("tx-drops-per-second"))
            s["mon_tx_queue_drops_ps"] = num(tr.get("tx-queue-drops-per-second"))
        out.append(s)
    return out


# --------------------------------------------------------------------------------------
# RoveComm (Nav board GPS / compass, SignalStack antenna heading)
# --------------------------------------------------------------------------------------


def _src_ip(packet):
    ip = packet.ip_address[0] if packet.ip_address else ""
    return ip[0] if isinstance(ip, tuple) else ip  # UDP packets carry (ip, port) here


class RoveCommGps:
    def __init__(self, args, hub: Hub, slog: SessionLog, stop: threading.Event):
        self.args, self.hub, self.slog, self.stop = args, hub, slog, stop
        rc_path = Path(args.rovecomm_path).resolve()
        if str(rc_path) not in sys.path:
            sys.path.insert(0, str(rc_path))
        if not hasattr(threading.Event, "isSet"):  # RoveComm uses the old alias, removed in newer Pythons
            threading.Event.isSet = threading.Event.is_set
        import rovecomm  # noqa: E402  (RoveComm_Python checkout)

        self.rovecomm = rovecomm
        self.manifest = rovecomm.get_manifest()
        self.data_ids = rovecomm.data_ids()
        nav = self.manifest["Nav"]
        self.nav_ip = args.nav_ip or nav["Ip"]
        self.id_gps = nav["Telemetry"]["GPSLatLonAlt"]["dataId"]
        self.id_compass = nav["Telemetry"].get("CompassData", {}).get("dataId")
        self.id_sats = nav["Telemetry"].get("SatelliteCountData", {}).get("dataId")
        self.id_lock_err = nav.get("Error", {}).get("GPSLockError", {}).get("dataId")
        ss = self.manifest.get("SignalStack", {})
        self.ss_ip = args.signalstack_ip or ss.get("Ip")
        self.id_ss_compass = ss.get("Telemetry", {}).get("CompassAngle", {}).get("dataId")
        self.sub_ips = [self.nav_ip] + ([self.ss_ip] if self.ss_ip and not args.no_signalstack else [])

        # RoveComm logs a full traceback for every failed send; we report failures ourselves.
        logging.getLogger("rovecomm").setLevel(logging.DEBUG if args.verbose else logging.CRITICAL)
        self._warned_route = False
        self._last_cb_error = -1e9
        self._start_rovecomm()
        self.hub.rovecomm_status = {"state": "subscribing", "last_packet": None, "nav_ip": self.nav_ip,
                                    "udp_port": self.rc.udp_node.RoveCommSocket.getsockname()[1]}
        self.thread = threading.Thread(target=self._subscriber, name="rovecomm-subscribe", daemon=True)
        self.thread.start()

    def _start_rovecomm(self):
        self.rc = self._open(self.args.rovecomm_udp_port, self.args.rovecomm_tcp_port)
        self.rc.set_callback(self.id_gps, self._safe(self.on_gps))
        if self.id_compass is not None:
            self.rc.set_callback(self.id_compass, self._safe(self.on_compass))
        if self.id_sats is not None:
            self.rc.set_callback(self.id_sats, self._safe(self.on_sats))
        if self.id_lock_err is not None:
            self.rc.set_callback(self.id_lock_err, self._safe(self.on_lock_error))
        if self.id_ss_compass is not None:
            self.rc.set_callback(self.id_ss_compass, self._safe(self.on_antenna))
        self.rc.set_default_callback(self._safe(self.on_any))

    def _safe(self, callback):
        """RoveComm's listener thread dies for good if a callback raises, so none may."""
        def wrapped(packet):
            try:
                callback(packet)
            except Exception as e:
                now = time.monotonic()
                if now - self._last_cb_error > 10:
                    self._last_cb_error = now
                    self.hub.event("error", f"Skipped a bad RoveComm packet (id {packet.data_id}): {type(e).__name__}: {e}")
        return wrapped

    def _revive(self):
        """Reopen RoveComm if its listener thread ever stops."""
        self.hub.event("error", "RoveComm listener stopped; restarting it")
        for close in (self.rc.udp_node.close_socket, self.rc.tcp_node.close_sockets):
            try:
                close()
            except Exception:
                pass
        try:
            self._start_rovecomm()
        except Exception as e:
            self.hub.event("error", f"RoveComm restart failed, will retry: {type(e).__name__}: {e}")

    def _open(self, udp_port, tcp_port):
        # Default is port 0 = any free port, so this never takes 11000/12000 from the base station
        # software (which can't control the rover without them). Nav replies to whatever port we
        # subscribed from. If a fixed port is asked for but busy, use a free one.
        for udp, tcp in ((udp_port, tcp_port), (0, 0)):
            try:
                rc = self.rovecomm.RoveComm(udp_port=udp, tcp_addr=("0.0.0.0", tcp))
                if udp != udp_port:
                    self.hub.event("warning", f"RoveComm UDP {udp_port} busy on this computer; using port "
                                   f"{rc.udp_node.RoveCommSocket.getsockname()[1]} instead")
                return rc
            except OSError as e:
                last = e
        raise last

    def _subscriber(self):
        while not self.stop.is_set():
            if not self.rc.thread.is_alive():
                self._revive()
            failed = []
            for ip in self.sub_ips:
                try:
                    ok = self.rc.udp_node.subscribe(ip)
                except Exception:
                    ok = 0
                if not ok:
                    failed.append(ip)
            if self.nav_ip in failed and not self._warned_route:
                self.hub.event("warning", f"Can't send RoveComm subscribe to Nav {self.nav_ip} - no route from this "
                                          f"computer? (check its IP / gateway). Will keep retrying.")
            self._warned_route = self.nav_ip in failed
            last = self.hub.rovecomm_status.get("last_packet")
            state = "receiving" if last and time.time() - last < 3 else ("no route to Nav" if self.nav_ip in failed else "subscribing")
            self.hub.rovecomm_status["state"] = state
            self.stop.wait(self.args.resubscribe_s)

    def close(self):
        try:
            # Only unsubscribe from Nav. Microcontroller boards track subscribers by IP alone, so
            # unsubscribing from them would also cut off base station software on this computer.
            self.rc.udp_node.write(self.rovecomm.RoveCommPacket(data_id=4, ip=self.nav_ip))
            self.rc.close_thread()
        except Exception:
            pass

    # --- callbacks (run on RoveComm's listener thread) ---
    def _gps_row(self, packet_name, **fields):
        t = time.time()
        row = {"time": now_iso(t), "epoch": round(t, 3), "packet": packet_name, **fields}
        self.slog.gps(row)
        return t

    def on_gps(self, packet):
        d = [finite(v) for v in packet.data] + [None] * 8
        lat, lon, alt, hacc, vacc, hdg_acc, fix, diff = d[:8]
        if lat is None or lon is None or (lat == 0 and lon == 0) or abs(lat) > 90 or abs(lon) > 180:
            return
        fix = int(fix) if fix is not None else None
        diff = bool(diff) if diff is not None else None
        t = self._gps_row("GPSLatLonAlt", lat=lat, lon=lon, alt_m=alt, hacc_m=hacc, vacc_m=vacc, heading_acc_deg=hdg_acc,
                          fix_type=fix, differential=diff, source_ip=_src_ip(packet))
        self.hub.update_gps({"epoch": t, "lat": lat, "lon": lon, "alt_m": alt, "hacc_m": hacc, "vacc_m": vacc,
                             "heading_acc_deg": hdg_acc, "fix_type": fix, "differential": diff},
                            self.args.track_min_dist, self.args.track_min_dt)

    def on_compass(self, packet):
        heading = finite(packet.data[0]) if packet.data else None
        if heading is not None:
            t = self._gps_row("CompassData", heading_deg=heading, source_ip=_src_ip(packet))
            with self.hub.lock:
                self.hub.gps["heading_deg"] = heading
                self.hub.gps.setdefault("epoch", t)

    def on_sats(self, packet):
        if packet.data:
            self._gps_row("SatelliteCountData", satellites=packet.data[0], source_ip=_src_ip(packet))
            with self.hub.lock:
                self.hub.gps["satellites"] = packet.data[0]

    def on_lock_error(self, packet):
        self._gps_row("GPSLockError", source_ip=_src_ip(packet))
        self.hub.event("warning", "Nav board reports GPS lock error")

    def on_antenna(self, packet):
        heading = finite(packet.data[0]) if packet.data else None
        if heading is not None:
            self.hub.antenna_heading = heading
            self.hub.publish("antenna", {"heading": heading})

    def on_any(self, packet):
        if packet.data_id in (0,):
            return
        board, ptype, pname = self.data_ids.get(packet.data_id, ("Unknown", "Unknown", "Unknown"))
        self.hub.rovecomm_status["last_packet"] = time.time()
        self.slog.rovecomm({"time": now_iso(), "epoch": round(time.time(), 3), "ip": _src_ip(packet),
                            "data_id": packet.data_id, "board": board, "type": ptype, "name": pname,
                            "data_type": packet.data_type, "data": list(packet.data)})


# --------------------------------------------------------------------------------------
# Web server (dashboard, live events, cached map tiles)
# --------------------------------------------------------------------------------------

_TRANSPARENT_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000105e8d34e0000000049454e44ae426082")
_MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript", ".css": "text/css",
         ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml",
         ".json": "application/json", ".geojson": "application/json", ".ico": "image/x-icon", ".webp": "image/webp"}
_TILE_RE = re.compile(r"^/tiles/([A-Za-z0-9_\-]+)/(\d{1,2})/(\d{1,7})/(\d{1,7})(\.(?:png|jpg|jpeg|webp))?$")


def make_handler(hub: Hub, args, slog: SessionLog, stop: threading.Event):
    web_dir = HERE / "web"
    tiles_dir = Path(args.tiles_dir).resolve()

    class Handler(BaseHTTPRequestHandler):
        server_version = "MRDTLinkMonitor/1.0"

        def log_message(self, fmt, *a):  # keep the console quiet
            log.debug("http %s - " + fmt, self.client_address[0], *a)

        def _send(self, code, body: bytes, ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, default=str, separators=(",", ":")).encode(), "application/json",
                       {"Cache-Control": "no-store"})

        def do_GET(self):
            url = urlparse(self.path)
            p = url.path
            try:
                if p == "/favicon.ico":
                    return self._send(204, b"", "image/x-icon")
                if p in ("/", "/index.html"):
                    return self._file(web_dir / "index.html")
                if p.startswith("/static/"):
                    return self._file(web_dir / p[len("/static/"):], root=web_dir)
                if p == "/api/state":
                    return self._json(hub.state())
                if p == "/api/history":
                    secs = float(parse_qs(url.query).get("seconds", ["900"])[0])
                    cutoff = time.time() - secs
                    with hub.lock:
                        rows = [h for h in hub.history if (h.get("epoch") or 0) >= cutoff]
                    return self._json(rows)
                if p == "/api/track":
                    with hub.lock:
                        return self._json(list(hub.track))
                if p == "/api/tiles":
                    return self._json(tile_sources(tiles_dir))
                if p == "/api/overlay":
                    f = Path(args.overlay)
                    if f.is_file():
                        return self._send(200, f.read_bytes(), "application/json")
                    return self._json({"type": "FeatureCollection", "features": []})
                if p == "/api/events":
                    return self._sse()
                m = _TILE_RE.match(p)
                if m:
                    return self._tile(*m.groups())
                self._send(404, b"not found", "text/plain")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        do_HEAD = do_GET

        def do_POST(self):
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, 65536)) if length else b"{}"
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return self._json({"error": "bad json"}, 400)
            if url.path == "/api/base":
                try:
                    lat, lon = float(data["lat"]), float(data["lon"])
                    assert -90 <= lat <= 90 and -180 <= lon <= 180
                except (KeyError, ValueError, TypeError, AssertionError):
                    return self._json({"error": "lat/lon required"}, 400)
                b = hub.set_base(lat, lon, data.get("source", "ui"))
                save_base(args, b, slog)
                hub.event("info", f"Base station location set to {lat:.7f}, {lon:.7f}")
                return self._json(b)
            if url.path == "/api/track/clear":
                with hub.lock:
                    hub.track.clear()
                hub.publish("track_clear", {})
                return self._json({"ok": True})
            if url.path == "/api/mark":
                text = str(data.get("text", "mark"))[:200]
                snap = hub.gps_snapshot()
                hub.event("info", f"MARK: {text} @ {snap.get('rover_lat')}, {snap.get('rover_lon')} "
                                  f"dist={snap.get('dist_to_base_m')} m")
                return self._json({"ok": True})
            self._json({"error": "not found"}, 404)

        def _file(self, path: Path, root: Path | None = None):
            try:
                path = path.resolve()
                if root is not None and root.resolve() not in path.parents:
                    return self._send(403, b"forbidden", "text/plain")
                data = path.read_bytes()
            except OSError:
                return self._send(404, b"not found", "text/plain")
            self._send(200, data, _MIME.get(path.suffix.lower(), "application/octet-stream"), {"Cache-Control": "no-cache"})

        def _tile(self, src, z, x, y, ext):
            base = tiles_dir / src / z / x
            for e in ([ext] if ext else []) + [".jpg", ".png", ".jpeg", ".webp"]:
                f = base / f"{y}{e}"
                if f.is_file():
                    return self._send(200, f.read_bytes(), _MIME.get(e, "image/png"), {"Cache-Control": "max-age=86400"})
            self._send(200, _TRANSPARENT_PNG, "image/png", {"X-Tile-Missing": "1", "Cache-Control": "no-cache"})

        def _sse(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            q = hub.subscribe()
            try:
                self.wfile.write(b"retry: 2000\n\n")
                self.wfile.flush()
                while not stop.is_set():
                    try:
                        msg = q.get(timeout=10)
                    except queue.Empty:
                        msg = b": keepalive\n\n"
                    self.wfile.write(msg)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                hub.unsubscribe(q)

    return Handler


def tile_sources(tiles_dir: Path):
    meta_file = tiles_dir / "sources.json"
    sources = []
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text())
            for key, m in meta.items():
                if (tiles_dir / key).is_dir():
                    sources.append({"id": key, **m, "url": f"/tiles/{key}/{{z}}/{{x}}/{{y}}.{m.get('ext', 'png')}"})
        except ValueError:
            pass
    known = {s["id"] for s in sources}
    if tiles_dir.is_dir():
        for d in sorted(tiles_dir.iterdir()):
            if d.is_dir() and d.name not in known:
                zooms = sorted(int(z.name) for z in d.iterdir() if z.is_dir() and z.name.isdigit())
                if zooms:
                    sources.append({"id": d.name, "name": d.name, "overlay": False, "minzoom": zooms[0],
                                    "maxzoom": zooms[-1], "url": f"/tiles/{d.name}/{{z}}/{{x}}/{{y}}", "attribution": ""})
    return sources


def save_base(args, base: dict, slog: SessionLog | None):
    try:
        Path(args.base_file).write_text(json.dumps(base, indent=2))
    except OSError as e:
        log.warning("could not save base location: %s", e)
    if slog:
        slog.write_json("base_location.json", base)


# --------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="MRDT radio link + rover position monitor",
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--check", action="store_true",
                   help="test radios, both bands, GPS, map and disk, print pass/fail, then exit")
    g = p.add_argument_group("radios (RouterOS API)")
    g.add_argument("--user", default=os.environ.get("MIKROTIK_USER", "admin"), help="API username (env MIKROTIK_USER)")
    g.add_argument("--password", default=os.environ.get("MIKROTIK_PASSWORD", ""), help="API password (env MIKROTIK_PASSWORD)")
    g.add_argument("--api-port", type=int, default=8728)
    g.add_argument("--api-timeout", type=float, default=2.0, help="seconds before a radio counts as unreachable")
    g.add_argument("--interval", type=float, default=1.0, help="poll period in seconds (all radios polled on the same tick)")
    g.add_argument("--radios-file", help="JSON list of radios to use instead of the RoveComm manifest "
                                         "(fields: name, host, side, link, optional port/user/password/peer)")
    g.add_argument("--links", default="2.4GHz",
                   help="which manifest radio entries to poll over the RouterOS API (comma list, or 'all'). The "
                        "MikroTik NetMetal ax pair is listed as 2.4GHz (10.0.0.11/.12); every band on them (2.4 + 5.8 GHz) "
                        "is reported. The 900MHz Rockets are Ubiquiti airOS and have no RouterOS API")
    g.add_argument("--only", help="further limit to radio names/hosts, e.g. Rover2.4GHz")
    g.add_argument("--peer-ping-count", type=int, default=3, help="radio-to-radio pings per poll (0 disables)")
    g.add_argument("--peer-ping-interval-ms", type=int, default=250,
                   help="gap between those pings; a reply slower than this counts as lost")
    g.add_argument("--no-host-ping", action="store_true", help="don't ICMP ping radios from this computer")
    g.add_argument("--ping-timeout", type=float, default=1.0)
    g.add_argument("--event-debounce", type=int, default=3, help="polls a link must stay up/down before it's an event")
    g.add_argument("--rediscover-s", type=float, default=60.0, help="how often to re-read radio config")

    g = p.add_argument_group("RoveComm / GPS")
    g.add_argument("--rovecomm-path", default=str(HERE / "RoveComm_Python"), help="RoveComm_Python checkout")
    g.add_argument("--nav-ip", help="override Nav board IP (default from manifest)")
    g.add_argument("--signalstack-ip", help="override SignalStack IP (default from manifest)")
    g.add_argument("--no-signalstack", action="store_true", help="don't subscribe to SignalStack antenna heading")
    g.add_argument("--rovecomm-udp-port", type=int, default=0,
                   help="local RoveComm port, 0 = any free one. Don't use 11000 on a computer that also runs the base station software")
    g.add_argument("--rovecomm-tcp-port", type=int, default=0, help="local RoveComm TCP port, 0 = any free one")
    g.add_argument("--resubscribe-s", type=float, default=5.0)
    g.add_argument("--check-gps-s", type=float, default=10, help="how long --check waits for a GPS position")
    g.add_argument("--no-rovecomm", action="store_true", help="radio stats only, no GPS")
    g.add_argument("--track-min-dist", type=float, default=0.5, help="m between track points on the map")
    g.add_argument("--track-min-dt", type=float, default=1.0, help="s between track points when stationary")
    g.add_argument("--base", help="base station lat,lon (otherwise last saved, or set it on the map)")

    g = p.add_argument_group("output")
    g.add_argument("--port", type=int, default=6969, help="web dashboard port")
    g.add_argument("--bind", default="0.0.0.0")
    g.add_argument("--log-dir", default=str(HERE / "logs"))
    g.add_argument("--tiles-dir", default=str(HERE / "tiles"))
    g.add_argument("--overlay", default=str(HERE / "overlay.geojson"), help="optional GeoJSON drawn on the map")
    g.add_argument("--base-file", default=str(HERE / "base_location.json"))
    g.add_argument("--history-s", type=float, default=3600, help="seconds of history kept in memory for the UI")
    g.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def load_radios(args) -> list[dict]:
    if args.radios_file:
        radios = json.loads(Path(args.radios_file).read_text())
    else:
        manifest = Path(args.rovecomm_path) / "manifest" / "manifest.json"
        try:
            radios = radios_from_manifest(manifest)
        except (OSError, ValueError) as e:
            log.warning("Could not read radios from %s (%s); using built-in list", manifest, e)
            radios = []
        if not radios:
            radios = [dict(r) for r in DEFAULT_RADIOS]
    if args.links and args.links.lower() != "all":
        want = {x.strip() for x in args.links.split(",")}
        radios = [r for r in radios if r["link"] in want]
    if args.only:
        keep = {x.strip() for x in args.only.split(",")}
        radios = [r for r in radios if r["name"] in keep or r["link"] in keep or r["host"] in keep]
    assign_peers(radios)
    return radios


def housekeeping(hub: Hub, slog: SessionLog, pollers, stop: threading.Event):
    """Every 5 s: sync logs to disk and tell the dashboard whether logging is really happening."""
    warned_space = False
    while not stop.wait(5):
        slog.sync()
        try:
            free_gb = round(shutil.disk_usage(slog.dir).free / 1e9, 1)
        except OSError:
            free_gb = None
        dead = [p.radio["name"] for p in pollers if not p.is_alive()]
        hub.health = {"t": time.time(), "log_ok": not slog.failing and not dead, "write_errors": slog.write_errors,
                      "free_gb": free_gb, "dead": dead}
        hub.publish("health", hub.health)
        if free_gb is not None and free_gb < 1 and not warned_space:
            warned_space = True
            hub.event("warning", f"Disk almost full: {free_gb} GB left for logs")


# --------------------------------------------------------------------------------------
# --check: go / no-go before driving
# --------------------------------------------------------------------------------------


def run_check(args, radios) -> int:
    """Exercise everything a session needs, using the same code the session runs. Returns an exit code."""
    results = []

    def report(level, what, detail=""):
        results.append(level)
        print(f"  [{level:4}] {what}" + (f": {detail}" if detail else ""), flush=True)

    print("This computer")
    try:
        Path(args.log_dir).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=args.log_dir) as t:
            t.write(b"x" * 1_000_000)
            t.flush()
            os.fsync(t.fileno())
        free = shutil.disk_usage(args.log_dir).free / 1e9
        report("PASS" if free > 2 else "FAIL", "log folder", f"writable, {free:.1f} GB free")
    except OSError as e:
        report("FAIL", "log folder", f"{args.log_dir}: {e}")
    try:
        with socket.socket() as t:
            t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            t.bind((args.bind, args.port))
        report("PASS", f"dashboard port {args.port}", "free")
    except OSError:
        report("WARN", f"dashboard port {args.port}", "already in use (is the monitor already running?)")

    tiles = [t for t in tile_sources(Path(args.tiles_dir)) if not t.get("overlay")]
    detailed = [t for t in tiles if t.get("maxzoom", 0) >= 18]
    bounds = next((t["bounds"] for t in detailed if t.get("bounds")), None)
    if detailed:
        report("PASS", "offline map", f"{detailed[0]['name']} to zoom {detailed[0]['maxzoom']}")
    else:
        report("FAIL", "offline map", "no detailed tiles: run cache_tiles.py while you have internet")
    if args.base or Path(args.base_file).is_file():
        report("PASS", "base station location", "set")
    else:
        report("WARN", "base station location", "not set: use 'Set base station' on the map, or distance stays blank")

    with tempfile.TemporaryDirectory() as tmp:
        hub, slog, stop = Hub(radios), SessionLog(Path(tmp) / "check"), threading.Event()
        quiet = logging.getLogger()
        old_level = quiet.level
        quiet.setLevel(logging.CRITICAL)
        bands_up: dict[str, set] = {}
        for r in radios:
            print(f"Radio {r['name']}")
            poller = RadioPoller(r, args, hub, slog, stop)
            raw = poller.poll(time.time(), 0)
            summarize(poller, raw)
            time.sleep(1)
            raw = poller.poll(time.time(), 30)
            rows = summarize(poller, raw)
            poller.disconnect()
            if not raw["reachable"]:
                why = "; ".join(raw["errors"])
                hint = ""
                if re.search("password|login", why, re.I):
                    hint = " -> wrong --user/--password, or that user lacks the api policy"
                elif "refused" in why:
                    hint = " -> API is off (/ip service enable api), or this computer isn't in its allowed addresses"
                elif raw.get("host_ping_ms") is not None:
                    hint = " -> it answers ping, so check the API service and its allowed addresses"
                else:
                    hint = " -> no ping either: check power, cabling, this computer's IP and the radio's gateway"
                report("FAIL", "API", why + hint)
                continue
            cfg = poller.cfg
            report("PASS", "API", f"{cfg.get('identity')} / {cfg.get('board')} / RouterOS {cfg.get('routeros')}, poll {raw['poll_ms']:.0f} ms")
            if raw["poll_ms"] > args.interval * 1000:
                report("WARN", "poll time", "slower than --interval, so some seconds will be skipped")
            if raw["errors"]:
                report("WARN", "commands", "; ".join(raw["errors"])[:300])
            if not cfg.get("wl"):
                report("FAIL", "wifi", "no wifi interfaces found on this device")
            elif {w["band_label"] for w in cfg["wl"]} < {"2.4GHz", "5.8GHz"}:
                report("WARN", "bands", "only " + ", ".join(w["band_label"] for w in cfg["wl"]) + " enabled; expected 2.4GHz and 5.8GHz")
            for s in rows:
                if not s.get("iface"):
                    continue
                name = f"{s['link']} ({s['iface']})"
                if s.get("registered"):
                    bands_up.setdefault(s["link"], set()).add(r["side"])
                    ok = s.get("rssi_dbm") is not None and s.get("tx_rate_mbps") is not None and s["tx_rate_mbps"] < 10000
                    report("PASS" if ok else "WARN", name, f"linked, {s.get('rssi_dbm')} dBm, rate {s.get('tx_rate_mbps')}/{s.get('rx_rate_mbps')} Mbps, "
                           f"channel {s.get('frequency_mhz')}" + ("" if ok else " (RSSI or rate missing or implausible)"))
                else:
                    report("FAIL", name, f"not linked to the other radio (state: {s.get('status')})")
            if args.peer_ping_count > 0 and r.get("peer"):
                loss = next((s.get("peer_ping_loss_pct") for s in rows), None)
                report("WARN" if loss is None or loss > 0 else "PASS", f"ping to {r['peer']}",
                       "no result (the user needs the test policy)" if loss is None else f"{loss:.0f}% loss")

        if not args.no_rovecomm:
            print("Rover GPS")
            gps = None
            try:
                gps = RoveCommGps(args, hub, slog, stop)
                end = time.time() + args.check_gps_s
                while time.time() < end and hub.gps.get("lat") is None:
                    time.sleep(0.2)
                g = dict(hub.gps)
                if g.get("lat") is None:
                    heard = hub.rovecomm_status.get("last_packet")
                    report("FAIL", f"Nav board {gps.nav_ip}", "sends data but no position yet (no GPS lock?)" if heard else
                           f"nothing received in {args.check_gps_s:.0f} s: is nav_board.py running, and can this computer ping it?")
                else:
                    detail = f"{g['lat']:.6f}, {g['lon']:.6f}, fix type {g.get('fix_type')}, {g.get('satellites', '?')} satellites"
                    report("PASS" if (g.get("fix_type") or 0) >= 2 else "WARN", f"Nav board {gps.nav_ip}", detail)
                    if bounds:
                        (s0, w0), (n0, e0) = bounds
                        inside = s0 <= g["lat"] <= n0 and w0 <= g["lon"] <= e0
                        report("PASS" if inside else "WARN", "rover on the cached map", "yes" if inside else
                               "no, the rover is outside the detailed tiles (expected if you aren't at the field)")
            except Exception as e:
                report("FAIL", "RoveComm", f"{type(e).__name__}: {e}")
            finally:
                stop.set()
                if gps:
                    gps.close()
        slog.close()
        for h in list(quiet.handlers):
            if isinstance(h, logging.FileHandler):
                quiet.removeHandler(h)
                h.close()
        quiet.setLevel(old_level)

    fails, warns = results.count("FAIL"), results.count("WARN")
    print(f"\n{'NOT READY' if fails else 'READY'}: {results.count('PASS')} passed, {warns} warning(s), {fails} failed")
    return 1 if fails else 0


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("librouteros").setLevel(logging.WARNING)
    if librouteros is None:
        sys.exit("librouteros is not installed: pip install -r requirements.txt")

    radios = load_radios(args)
    if not radios:
        sys.exit("no radios to poll")
    if args.check:
        sys.exit(run_check(args, radios))
    session_dir = Path(args.log_dir) / datetime.now().strftime("%Y%m%d_%H%M%S")
    slog = SessionLog(session_dir)
    hub = Hub(radios, args.history_s, args.interval)
    hub.log_dir = str(session_dir)
    slog.on_error = lambda text: hub.event("error", text)
    stop = threading.Event()

    # Base station location: CLI > last saved
    if args.base:
        lat, lon = (float(x) for x in args.base.split(","))
        save_base(args, hub.set_base(lat, lon, "cli"), slog)
    elif Path(args.base_file).is_file():
        try:
            b = json.loads(Path(args.base_file).read_text())
            hub.set_base(b["lat"], b["lon"], "saved")
            slog.write_json("base_location.json", hub.base)
        except (ValueError, KeyError, OSError):
            pass

    ThreadingHTTPServer.daemon_threads = True
    try:
        server = ThreadingHTTPServer((args.bind, args.port), make_handler(hub, args, slog, stop))
    except OSError as e:
        sys.exit(f"Can't open dashboard port {args.port}: {e}. Is the monitor already running? Use --port to pick another.")

    slog.write_json("session.json", {
        "started": now_iso(), "host": socket.gethostname(), "python": sys.version, "platform": platform.platform(),
        "args": {k: ("***" if k == "password" and v else v) for k, v in vars(args).items()},
        "radios": radios, "librouteros": getattr(librouteros, "__version__", "?"),
    })

    gps = None
    if not args.no_rovecomm:
        try:
            gps = RoveCommGps(args, hub, slog, stop)
            log.info("RoveComm: subscribed to Nav %s (GPS id %s)%s", gps.nav_ip, gps.id_gps,
                     f" and SignalStack {gps.ss_ip}" if len(gps.sub_ips) > 1 else "")
        except Exception as e:
            hub.rovecomm_status = {"state": f"error: {e}", "last_packet": None}
            hub.event("error", f"RoveComm disabled: {type(e).__name__}: {e} (check --rovecomm-path)")

    for r in radios:
        log.info("radio %-18s %-15s peer %s", r["name"], r["host"], r.get("peer"))
    pollers = [RadioPoller(r, args, hub, slog, stop) for r in radios]
    for t in pollers:
        t.start()
    threading.Thread(target=housekeeping, args=(hub, slog, pollers, stop), name="housekeeping", daemon=True).start()

    log.info("Logging to %s", session_dir)
    log.info("Dashboard: http://localhost:%d  (or http://<this computer's IP>:%d)", args.port, args.port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        log.info("stopping...")
    finally:
        stop.set()
        server.server_close()
        if gps:
            gps.close()
        for t in pollers:
            t.join(args.api_timeout * 3 + 3)
            t.disconnect()
        slog.close()
        log.info("Logs saved in %s", session_dir)


if __name__ == "__main__":
    main()
