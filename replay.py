#!/usr/bin/env python3
"""
MRDT Link Replay
================

Plays back a session recorded by link_monitor.py and reports how the link did, including how much
each band (2.4 GHz / 5.8 GHz) was really used. Works offline and never talks to the radios.

    python replay.py                                  # newest session in ./logs
    python replay.py logs/20261212_100149             # a session folder
    python replay.py 20261212_100149.zip              # or a zip of one
    python replay.py logs/20261212_100149 --summary   # print the report and exit, no web page

Then open http://localhost:6970.

Reads radio_summary.csv, gps.csv, events.log and session.json. It does not read radio_config.jsonl,
which contains the WiFi passphrase.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import statistics
import sys
import threading
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from link_monitor import HERE, finite, haversine_m, make_handler

# A NetMetal ax band tops out at 2402 Mbps. RouterOS counters sometimes jump by 2^32 when an interface
# drops, which the monitor logs as tens of Gbps; anything above this is that glitch, not traffic.
MAX_PLAUSIBLE_MBPS = 2500
# Less than this in a second is keepalives and bridge housekeeping, not rover traffic.
MIN_TRAFFIC_MBPS = 0.03
# An idle band at or above this signal counts as a possible alternative. In the 2026-12-12 session,
# 2.4 GHz by itself averaged 24% ping loss above this level and 79% below it.
USABLE_RSSI_DBM = -70
GOOD_TELEMETRY = 0.7   # share of the Nav board's normal packet rate
MIN_OUTAGE_S = 3       # shorter losses count in the totals but aren't listed
NAV_OFF_S = 30         # GPS silent this long while pings get through means the Nav board stopped, not the link
ROVER_SIDE_S = 10      # no telemetry this long with every radio ping answered: the fault is behind the rover radio
OUTAGE_BRIDGE_S = 3    # losses closer together than this are one outage
RSSI_BIN_DB = 5

GOOD, DEGRADED, LOST = "good", "degraded", "lost"


# --------------------------------------------------------------------------------------
# Reading a session (folder or zip)
# --------------------------------------------------------------------------------------


class SessionFiles:
    """The same file access for a session folder and a zip of one."""

    def __init__(self, path: Path):
        self.zip = None
        if path.is_dir():
            self.dir = path
            if not (path / "radio_summary.csv").is_file():
                inner = sorted(p.parent for p in path.glob("*/radio_summary.csv"))
                if not inner:
                    raise FileNotFoundError(f"no radio_summary.csv in {path}")
                self.dir = inner[-1]
            self.name = self.dir.resolve().name
        elif zipfile.is_zipfile(path):
            self.zip = zipfile.ZipFile(path)
            found = sorted(n for n in self.zip.namelist() if n.rsplit("/", 1)[-1] == "radio_summary.csv")
            if not found:
                raise FileNotFoundError(f"no radio_summary.csv in {path}")
            self.prefix = found[-1][: -len("radio_summary.csv")]
            self.name = self.prefix.strip("/").rsplit("/", 1)[-1] or path.stem
        else:
            raise FileNotFoundError(f"{path} is not a session folder or a zip")

    def lines(self, name: str):
        """Lines of a text file, or nothing if it's missing. A power cut can leave NULs at the end."""
        try:
            raw = self.zip.open(self.prefix + name) if self.zip else open(self.dir / name, "rb")
        except (KeyError, OSError):
            return
        with raw, io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="") as f:
            for line in f:
                yield line.replace("\0", "")

    def rows(self, name: str):
        return csv.DictReader(self.lines(name))

    def json(self, name: str) -> dict:
        try:
            out = json.loads("".join(self.lines(name)))
        except ValueError:
            return {}
        return out if isinstance(out, dict) else {}


def newest_session(log_dir: Path) -> Path:
    found = sorted(p.parent for p in log_dir.glob("*/radio_summary.csv"))
    if not found:
        raise FileNotFoundError(f"no sessions in {log_dir}; pass a session folder or zip")
    return found[-1]


# --------------------------------------------------------------------------------------
# Building the timeline: one slot per poll interval, every series the same length
# --------------------------------------------------------------------------------------


def parse_latlon(text):
    try:
        lat, lon = (float(x) for x in str(text).split(","))
        return {"lat": lat, "lon": lon}
    except ValueError:
        return None


def load_session(path: Path, base: dict | None = None) -> dict:
    files = SessionFiles(path)
    info = files.json("session.json")
    args = info.get("args") or {}
    step = finite(args.get("interval")) or 1.0

    rows = []
    for r in files.rows("radio_summary.csv"):
        epoch = finite(r.get("epoch"))
        if epoch is not None and r.get("link") and r.get("side") in ("rover", "base"):
            rows.append((epoch, r))
    if not rows:
        raise ValueError("radio_summary.csv has no samples")
    t0, t1 = min(e for e, _ in rows), max(e for e, _ in rows)
    n = int(round((t1 - t0) / step)) + 1

    def blank():
        return [None] * n

    # Until a radio answers, the monitor can't tell its bands apart; keep the ones that really linked.
    linked = {r["link"] for _, r in rows if r.get("registered") == "True"}
    names = sorted(linked or {r["link"] for _, r in rows}, key=lambda b: finite(re.sub(r"[^\d.]", "", b)) or 0)
    side_cols = ("reg", "rssi", "tx_rate", "rx_rate", "rx", "tx", "rx_err")
    sides = {b: {s: {c: blank() for c in side_cols} for s in ("base", "rover")} for b in names}
    dev_cols = ("ok", "loss", "ping", "volt", "temp", "cpu")
    dev = {s: {c: blank() for c in dev_cols} for s in ("base", "rover")}
    glitches = 0

    for epoch, r in rows:
        i, side = int(round((epoch - t0) / step)), r["side"]
        ok = r.get("reachable") == "True"
        d = dev[side]
        d["ok"][i] = ok
        if not ok:
            continue
        for col, key in (("loss", "peer_ping_loss_pct"), ("ping", "peer_ping_avg_ms"), ("volt", "voltage_v"),
                         ("temp", "temperature_c"), ("cpu", "cpu_load_pct")):
            d[col][i] = finite(r.get(key))
        if r["link"] not in sides:
            continue
        s = sides[r["link"]][side]
        s["reg"][i] = r.get("registered") == "True"
        s["rssi"][i] = finite(r.get("rssi_dbm"))
        s["tx_rate"][i] = finite(r.get("tx_rate_mbps"))
        s["rx_rate"][i] = finite(r.get("rx_rate_mbps"))
        rx, tx = finite(r.get("wl_rx_mbps")), finite(r.get("wl_tx_mbps"))
        if max(rx or 0, tx or 0) > MAX_PLAUSIBLE_MBPS:
            glitches += 1
            continue
        s["rx"][i], s["tx"][i], s["rx_err"][i] = rx, tx, finite(r.get("wl_rx_error"))

    # One view of each band. The base radio is wired to the logging PC, so it keeps reporting when the
    # link is down; the rover's own numbers fill in only where the base has none.
    def prefer(a, b):
        return [x if x is not None else y for x, y in zip(a, b)]

    bands = {}
    for b in names:
        bs, rv = sides[b]["base"], sides[b]["rover"]
        band = {
            "reg": prefer(bs["reg"], rv["reg"]),
            "rssi": bs["rssi"], "rssi_rover": rv["rssi"],
            "to_base": prefer(bs["rx"], rv["tx"]), "to_rover": prefer(bs["tx"], rv["rx"]),
            "rate_to_base": prefer(bs["rx_rate"], rv["tx_rate"]), "rate_to_rover": prefer(bs["tx_rate"], rv["rx_rate"]),
            "rx_err": bs["rx_err"],
        }
        band["air"] = [airtime_pct(*x) for x in zip(band["to_base"], band["rate_to_base"],
                                                    band["to_rover"], band["rate_to_rover"])]
        bands[b] = band

    gps, telemetry, rate = load_gps(files, t0, step, n)
    base = base or parse_base(files.json("base_location.json")) or parse_latlon(args.get("base"))
    base_known = base is not None
    if base is None:
        first = next((i for i in range(n) if gps["lat"][i] is not None), None)
        if first is not None:
            base = {"lat": gps["lat"][first], "lon": gps["lon"][first]}
    gps["dist"] = [round(haversine_m(base["lat"], base["lon"], la, lo), 1) if la is not None else None
                   for la, lo in zip(gps["lat"], gps["lon"])]

    loss = prefer(dev["base"]["loss"], dev["rover"]["loss"])
    for a, b in runs([i for i in range(n) if telemetry[i] == 0], step, step):
        if (b - a + 1) * step >= NAV_OFF_S and (mean(loss[a:b + 1]) or 0) < 50 and any(x is not None for x in loss[a:b + 1]):
            telemetry[a:b + 1] = [None] * (b - a + 1)
    state, active = [], []
    for i in range(n):
        regs = [bands[b]["reg"][i] for b in names]
        state.append(link_state(loss[i], telemetry[i], regs))
        traffic = {b: (bands[b]["to_base"][i] or 0) + (bands[b]["to_rover"][i] or 0) for b in names}
        top = max(traffic, key=traffic.get)
        active.append(top if sum(traffic.values()) >= MIN_TRAFFIC_MBPS else None)

    offset = timedelta(0)
    try:
        offset = datetime.fromisoformat(info.get("started") or rows[0][1]["time"]).utcoffset() or offset
    except (KeyError, ValueError):
        pass
    start = next((i for i, ok in enumerate(dev["rover"]["ok"]) if ok), 0)

    s = {
        "name": files.name, "t0": t0, "step": step, "n": n, "utc_offset_s": offset.total_seconds(),
        "start": start, "band_names": names, "bands": bands, "loss": loss,
        "ping": prefer(dev["base"]["ping"], dev["rover"]["ping"]), "telemetry": telemetry, "telemetry_rate": rate,
        "state": state, "active": active, "gps": gps, "base": base, "base_known": base_known,
        "rover": {k: dev["rover"][k] for k in ("ok", "volt", "temp", "cpu")},
        "base_radio": {k: dev["base"][k] for k in ("ok", "volt", "temp", "cpu")},
        "events": load_events(files, offset), "glitches": glitches,
    }
    s["report"] = analyze(s)
    return s


def parse_base(d: dict):
    lat, lon = finite(d.get("lat")), finite(d.get("lon"))
    return {"lat": lat, "lon": lon} if lat is not None and lon is not None else None


def airtime_pct(down, down_rate, up, up_rate):
    """Least share of the second the band must have spent sending: traffic / PHY rate, both ways.
    Retries, preambles and acknowledgements aren't reported by RouterOS, so the real figure is higher."""
    if down is None or up is None:
        return None
    total = 0.0
    for mbps, rate in ((down, down_rate), (up, up_rate)):
        if mbps:
            if not rate:
                return None
            total += mbps / rate
    return round(min(100.0, total * 100), 2)


def link_state(loss, telemetry, regs):
    """How usable the link was in one slot; None when nothing measured it."""
    if all(r is None for r in regs):
        return None
    if not any(regs):
        return LOST
    if loss is None and telemetry is None:
        return None
    if loss is not None and loss >= 100 or loss is None and telemetry == 0:
        return LOST
    if (loss or 0) == 0 and (telemetry is None or telemetry >= GOOD_TELEMETRY):
        return GOOD
    return DEGRADED


def load_gps(files: SessionFiles, t0: float, step: float, n: int):
    """Position per slot, plus the share of Nav GPS packets that made it across the link."""
    gps = {k: [None] * n for k in ("lat", "lon", "hacc", "heading", "sats")}
    count = Counter()
    for r in files.rows("gps.csv"):
        epoch = finite(r.get("epoch"))
        i = int((epoch - t0) // step) if epoch is not None else -1
        if not 0 <= i < n:
            continue
        kind = r.get("packet")
        if kind == "GPSLatLonAlt":
            count[i] += 1
            if finite(r.get("fix_type")) not in (0, 5):  # 0 = no fix, 5 = time only
                gps["lat"][i], gps["lon"][i] = finite(r.get("lat")), finite(r.get("lon"))
                gps["hacc"][i] = finite(r.get("hacc_m"))
        elif kind == "CompassData":
            h = finite(r.get("heading_deg"))
            gps["heading"][i] = round(h, 1) if h is not None else None
        elif kind == "SatelliteCountData":
            gps["sats"][i] = finite(r.get("satellites"))
    telemetry, normal = [None] * n, None
    if count:
        normal = statistics.median(count.values())
        for i in range(min(count), n):  # before the first packet the Nav board may just be off
            telemetry[i] = round(min(1.0, count[i] / normal), 2)
    return gps, telemetry, (normal / step if normal else None)


_EVENT_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3}) (\w+) [^:]+: (.*)$")


def load_events(files: SessionFiles, offset: timedelta) -> list[dict]:
    out = []
    for line in files.lines("events.log"):
        m = _EVENT_RE.match(line.rstrip())
        if m:
            t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(offset)).timestamp()
            out.append({"t": t + int(m.group(2)) / 1000, "level": m.group(3).lower(), "text": m.group(4)})
    return out


# --------------------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------------------


def mean(values):
    v = [x for x in values if x is not None]
    return statistics.fmean(v) if v else None


def median(values):
    v = [x for x in values if x is not None]
    return statistics.median(v) if v else None


def percentile(values, p):
    v = sorted(x for x in values if x is not None)
    return v[min(len(v) - 1, int(p * len(v)))] if v else None


def analyze(s: dict) -> dict:
    """Everything is scored from the first time the rover radio answered, so setup doesn't count."""
    step, names, bands = s["step"], s["band_names"], s["bands"]
    idx = [i for i in range(s["start"], s["n"]) if s["state"][i] is not None]
    total = len(idx) or 1
    state_s = Counter(s["state"][i] for i in idx)

    # Traffic can stall completely on a dying link, so also track which band last carried it.
    carrier, last = {}, None
    for i in range(s["start"], s["n"]):
        if s["active"][i]:
            last = s["active"][i]
        elif last and bands[last]["reg"][i] is False:
            last = None
        carrier[i] = last

    usage = {}
    for b in names:
        band = bands[b]
        on = [i for i in idx if s["active"][i] == b]
        usage[b] = {
            "linked_pct": 100 * sum(bool(band["reg"][i]) for i in idx) / total,
            "carrying_pct": 100 * len(on) / total,
            "mb_to_base": megabytes(band["to_base"], s["start"], step),
            "mb_to_rover": megabytes(band["to_rover"], s["start"], step),
            "avg_mbps": mean((band["to_base"][i] or 0) + (band["to_rover"][i] or 0) for i in on),
            "peak_mbps": peak_mbps(band, s["start"], s["n"]),
            "air_avg_pct": mean(band["air"][i] for i in idx),
            "air_p95_pct": percentile((band["air"][i] for i in idx), 0.95),
            "rssi_median": median(band["rssi"][i] for i in idx),
            "rssi_min": min((band["rssi"][i] for i in idx if band["rssi"][i] is not None), default=None),
            "rate_median": median(band["rate_to_base"][i] for i in on),
        }
    all_mb = sum(u["mb_to_base"] + u["mb_to_rover"] for u in usage.values())
    for u in usage.values():
        u["share_pct"] = 100 * (u["mb_to_base"] + u["mb_to_rover"]) / all_mb if all_mb else None

    # The rover radio answered every ping but nothing behind it got through: wiring or power on the
    # rover, which no change of band would fix
    rover_side = [(a, b) for a, b in runs([i for i in idx if s["telemetry"][i] == 0 and s["loss"][i] == 0], step, step)
                  if (b - a + 1) * step >= ROVER_SIDE_S]
    not_radio = {i for a, b in rover_side for i in range(a - 1, b + 2)}

    # Seconds with a bad link while another linked band with a strong signal sat unused
    missed = Counter()
    for i in idx:
        if s["state"][i] == GOOD or not carrier[i] or i in not_radio:
            continue
        for b in names:
            rssi = bands[b]["rssi"][i]
            if b != carrier[i] and bands[b]["reg"][i] and rssi is not None and rssi >= USABLE_RSSI_DBM:
                missed[b] += 1
    bad = state_s[DEGRADED] + state_s[LOST]

    switches, prev = 0, None
    for i in idx:
        a = s["active"][i]
        if a and prev and a != prev:
            switches += 1
        prev = a or prev

    by_rssi = {}
    for b in names:
        bins: dict[int, list[int]] = {}
        for i in idx:
            rssi = bands[b]["rssi"][i]
            if carrier[i] == b and rssi is not None and s["loss"][i] is not None:
                bins.setdefault(int(rssi // RSSI_BIN_DB) * RSSI_BIN_DB, []).append(i)
        by_rssi[b] = [{"from": k, "to": k + RSSI_BIN_DB, "seconds": len(v) * step,
                       "loss_pct": mean(s["loss"][i] for i in v), "rate_mbps": median(bands[b]["rate_to_base"][i] for i in v)}
                      for k, v in sorted(bins.items(), reverse=True) if len(v) >= 10]

    # Where each band starts losing pings, and how the idle band did when it had to work alone at a
    # usable signal compared with staying on a band that was past that point
    knee = {}
    for b, bins in by_rssi.items():
        k = next((x["to"] for x in bins if x["loss_pct"] > 10), None)
        if k is not None and k < bins[0]["to"]:
            knee[b] = k
    alone = {}
    for b in missed:
        usable = [i for i in idx if bands[b]["reg"][i] and (bands[b]["rssi"][i] or -999) >= USABLE_RSSI_DBM]
        solo = [i for i in usable if not any(bands[o]["reg"][i] for o in names if o != b)]
        stuck = [i for i in usable if carrier[i] not in (None, b) and carrier[i] in knee
                 and (bands[carrier[i]]["rssi"][i] or 0) < knee[carrier[i]]]
        if len(solo) * step >= 30 and stuck:
            alone[b] = {"seconds": len(solo) * step, "loss_pct": mean(s["loss"][i] for i in solo),
                        "stuck_loss_pct": mean(s["loss"][i] for i in stuck)}

    ok = s["base_radio"]["ok"]
    seen = next((i for i, x in enumerate(ok) if x), s["n"])
    base_gone = runs([i for i in range(seen, s["n"]) if ok[i] is False], step, OUTAGE_BRIDGE_S)

    report = {
        "scored_s": total * step, "unscored_s": (s["n"] - s["start"] - len(idx)) * step,
        "state_s": {k: state_s[k] * step for k in (GOOD, DEGRADED, LOST)},
        "state_pct": {k: 100 * state_s[k] / total for k in (GOOD, DEGRADED, LOST)},
        "telemetry_pct": pct(mean(s["telemetry"][i] for i in idx)),
        "usage": usage, "by_rssi": by_rssi, "switches": switches,
        "missed_s": {b: c * step for b, c in missed.items()}, "knee_dbm": knee, "alone": alone, "bad_s": bad * step,
        "outages": find_outages(s, idx), "base_unreachable": base_gone, "rover_side": rover_side,
        "max_dist_m": max((d for d in s["gps"]["dist"] if d is not None), default=None),
    }
    report["findings"] = findings(s, report)
    return report


def pct(x):
    return None if x is None else 100 * x


def megabytes(mbps, start, step):
    """Each rate is the average since the previous poll, so weight it by that gap (at most 5 slots)."""
    total, prev = 0.0, start - 1
    for i in range(start, len(mbps)):
        if mbps[i] is not None:
            total += mbps[i] / 8 * min(i - prev, 5) * step
            prev = i
    return total


def peak_mbps(band, start, n, slots=3):
    """Highest 3-poll average. RouterOS sometimes repeats its counters for one poll, which reads as 0 and
    then double, so a single poll can overstate the peak."""
    v = [(a or 0) + (b or 0) for a, b in zip(band["to_base"][start:n], band["to_rover"][start:n])]
    return max((statistics.fmean(v[i:i + slots]) for i in range(len(v) - slots + 1)), default=None)


def runs(indexes, step, bridge_s):
    """Group slot numbers into [first, last] runs, joining those less than bridge_s apart."""
    out = []
    for i in indexes:
        if out and (i - out[-1][1]) * step <= bridge_s:
            out[-1][1] = i
        else:
            out.append([i, i])
    return out


def find_outages(s: dict, idx: list[int]) -> list[dict]:
    out = []
    for a, b in runs([i for i in idx if s["state"][i] == LOST], s["step"], OUTAGE_BRIDGE_S):
        seconds = (b - a + 1) * s["step"]
        if seconds < MIN_OUTAGE_S:
            continue
        span = range(a, b + 1)
        dist = [s["gps"]["dist"][i] for i in range(max(0, a - 30), b + 1)]  # last position before it dropped
        out.append({"i": a, "seconds": seconds,
                    "rssi": {n: median(s["bands"][n]["rssi"][i] for i in span) for n in s["band_names"]},
                    "dist_m": next((d for d in reversed(dist) if d is not None), None)})
    return out


def dur(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def findings(s: dict, r: dict) -> list[dict]:
    """Plain-language conclusions. i = the moment to jump to, if there is one."""
    out = []

    def add(level, text, i=None):
        out.append({"level": level, "text": text, "i": i})

    p = r["state_pct"]
    worst = max(r["outages"], key=lambda o: o["seconds"], default=None)
    add("good" if p[GOOD] >= 95 else "warn" if p[GOOD] >= 80 else "bad",
        f"The link was good {p[GOOD]:.0f}% of the time, degraded {p[DEGRADED]:.0f}% and lost {p[LOST]:.0f}%."
        + (f" The longest outage was {dur(worst['seconds'])}." if worst else ""), worst and worst["i"])

    used = sorted(r["usage"].items(), key=lambda kv: -(kv[1]["share_pct"] or 0))
    if len(used) > 1 and used[0][1]["share_pct"] is not None:
        (top, a), (other, b) = used[0], used[-1]
        add("info", f"{top} carried {a['share_pct']:.1f}% of the data. {other} carried {b['share_pct']:.1f}%, "
                    f"although it was linked {b['linked_pct']:.0f}% of the time.")
    for b, seconds in r["missed_s"].items():
        if seconds >= 10:
            first = next((o["i"] for o in r["outages"] if (o["rssi"].get(b) or -999) >= USABLE_RSSI_DBM), None)
            text = (f"{b} was linked at {USABLE_RSSI_DBM} dBm or better but not used for {dur(seconds)} of the "
                    f"{dur(r['bad_s'])} of bad link.")
            alone = r["alone"].get(b)
            if alone and alone["loss_pct"] is not None and alone["stuck_loss_pct"] is not None:
                text += (f" For the {dur(alone['seconds'])} it ran alone at that signal, ping loss averaged {alone['loss_pct']:.0f}%, "
                         f"against {alone['stuck_loss_pct']:.0f}% when traffic stayed on the weak band.")
            add("bad", text, first)
    if r["switches"] >= 4:
        add("warn", f"Traffic changed bands {r['switches']} times. A change usually drops a few seconds of video and control.")
    for b, bins in r["by_rssi"].items():
        knee = r["knee_dbm"].get(b)
        if knee is not None:
            weak = [x for x in bins if x["to"] <= knee]
            loss = sum(x["loss_pct"] * x["seconds"] for x in weak) / sum(x["seconds"] for x in weak)
            add("warn", f"{b} stopped being dependable below {knee} dBm: ping loss averaged {loss:.0f}% there.")
    if r["rover_side"]:
        times = ", ".join(f"{clock(s, a)} ({dur((b - a + 1) * s['step'])})" for a, b in r["rover_side"])
        add("warn", f"Rover telemetry stopped while the radios still answered every ping, at {times}. "
                    "That points to the rover's own Ethernet or power, not the RF link.", r["rover_side"][0][0])
    for a, b in r["base_unreachable"]:
        add("warn", f"The logging PC couldn't reach the base radio for about {dur((b - a + 1) * s['step'])}. That path is wired, "
                    "so check the cable, PoE or a radio reboot rather than the RF link.", a)
    if not s["base_known"] and r["max_dist_m"] is not None:
        add("info", "The base station location wasn't set, so distances are from where the rover's GPS log starts. "
                    "Pass --base lat,lon to fix that.")
    if s["glitches"]:
        add("info", f"Ignored {s['glitches']} impossible traffic reading{'s' if s['glitches'] > 1 else ''} "
                    f"(over {MAX_PLAUSIBLE_MBPS} Mbps) caused by a RouterOS counter jump.")
    return out


# --------------------------------------------------------------------------------------
# Text report and web page
# --------------------------------------------------------------------------------------


def clock(s, i):
    return datetime.fromtimestamp(s["t0"] + i * s["step"], timezone(timedelta(seconds=s["utc_offset_s"]))).strftime("%H:%M:%S")


def print_report(s: dict):
    r = s["report"]

    def f(v, d=0, unit=""):
        return "-" if v is None else f"{v:.{d}f}{unit}"

    print(f"\nSession {s['name']}: {clock(s, 0)} to {clock(s, s['n'] - 1)}, scored from {clock(s, s['start'])} ({dur(r['scored_s'])})")
    print("\nFindings")
    for x in r["findings"]:
        print(f"  [{x['level']:4}] {x['text']}" + (f" (at {clock(s, x['i'])})" if x["i"] is not None else ""))
    print("\nBand use")
    rows = [("Share of data", "share_pct", 1, "%"), ("Time linked", "linked_pct", 0, "%"), ("Time carrying traffic", "carrying_pct", 0, "%"),
            ("Rover to base", "mb_to_base", 1, " MB"), ("Base to rover", "mb_to_rover", 1, " MB"),
            ("Average when carrying", "avg_mbps", 2, " Mbps"), ("Peak (3s average)", "peak_mbps", 1, " Mbps"),
            ("Airtime, average (minimum)", "air_avg_pct", 1, "%"), ("Airtime, 95th pct (minimum)", "air_p95_pct", 1, "%"),
            ("Median signal at base", "rssi_median", 0, " dBm"), ("Weakest signal at base", "rssi_min", 0, " dBm")]
    print(f"  {'':30}" + "".join(f"{b:>14}" for b in s["band_names"]))
    for label, key, d, unit in rows:
        print(f"  {label:30}" + "".join(f"{f(r['usage'][b][key], d, unit):>14}" for b in s["band_names"]))
    print("\nPing loss by signal, while that band was carrying traffic")
    for b in s["band_names"]:
        for x in r["by_rssi"][b]:
            print(f"  {b:8}{x['from']:>5} to {x['to']:>4} dBm  {x['loss_pct']:5.1f}% loss   {f(x['rate_mbps']):>5} Mbps PHY   {dur(x['seconds'])}")
    print(f"\nLongest outages ({len(r['outages'])} of {MIN_OUTAGE_S}s or more)")
    for o in sorted(r["outages"], key=lambda o: -o["seconds"])[:10]:
        print(f"  {clock(s, o['i'])}  {dur(o['seconds']):>8}  " + "  ".join(f"{b} {f(v, 0, ' dBm')}" for b, v in o["rssi"].items())
              + f"  {f(o['dist_m'], 0, ' m')}")
    print()


def serve(session: dict, args):
    body = json.dumps(session, separators=(",", ":")).encode()
    stop = threading.Event()
    web_dir = HERE / "web"

    class Handler(make_handler(None, args, None, stop)):  # static files, map tiles and overlay come from the monitor
        def do_GET(self):
            path = urlparse(self.path).path
            try:
                if path in ("/", "/index.html"):
                    return self._file(web_dir / "replay.html")
                if path == "/api/session":
                    return self._send(200, body, "application/json", {"Cache-Control": "no-store"})
                if path.startswith("/api/") and path not in ("/api/tiles", "/api/overlay"):
                    return self._send(404, b"not found", "text/plain")  # live-only
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return None
            return super().do_GET()

        do_HEAD = do_GET

        def do_POST(self):
            self._send(405, b"replay is read-only", "text/plain")

    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    server.daemon_threads = True
    print(f"Replay: http://localhost:{args.port}   (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv=None):
    p = argparse.ArgumentParser(description="Play back and score a session recorded by link_monitor.py",
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("session", nargs="?", type=Path, help="session folder or zip (default: newest in --log-dir)")
    p.add_argument("--summary", action="store_true", help="print the report and exit")
    p.add_argument("--base", help="base station lat,lon, if it wasn't set during the session")
    p.add_argument("--port", type=int, default=6970)
    p.add_argument("--bind", default="127.0.0.1", help="use 0.0.0.0 to let other computers open it")
    p.add_argument("--log-dir", type=Path, default=HERE / "logs")
    p.add_argument("--tiles-dir", default=str(HERE / "tiles"))
    p.add_argument("--overlay", default=str(HERE / "overlay.geojson"))
    args = p.parse_args(argv)
    base = parse_latlon(args.base) if args.base else None
    if args.base and not base:
        p.error("--base must look like 37.95,-91.78")
    try:
        session = load_session(args.session or newest_session(args.log_dir), base)
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        sys.exit(f"Can't load the session: {e}")
    print_report(session)
    if not args.summary:
        try:
            serve(session, args)
        except OSError as e:
            sys.exit(f"Can't open port {args.port}: {e} (try --port)")


if __name__ == "__main__":
    main()
