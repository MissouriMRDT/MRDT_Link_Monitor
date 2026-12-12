#!/usr/bin/env python3
"""
Fake field test: simulates the MikroTik NetMetal ax pair (RouterOS v7 API, 2.4 + 5.8 GHz) and the Nav board (RoveComm GPS)
on this computer, so you can try the dashboard at home.

    python tools/fake_field.py                       # terminal 1
    python link_monitor.py --radios-file tools/fake_radios.json --nav-ip 127.0.0.1 \
        --base 37.95040,-91.78780 --log-dir logs_fake   # terminal 2
    open http://localhost:6969

The rover drives laps around the old golf course; signal falls off with distance from the
base station, and 5.8 GHz drops out first on the long run. Every 120 s the rover radio stops
answering for ~8 s (as if every link dropped) to show how outages look.
"""

from __future__ import annotations

import math
import random
import socket
import socketserver
import struct
import threading
import time

BASE = (37.95040, -91.78780)
API_PORTS = {"RoverNetMetal": 18703, "BasestationNetMetal": 18704}
T0 = time.time()


# ------------------------------------------------------------------ rover motion
def rover_state(t=None):
    """Laps around a 500 m x 300 m loop, then a straight run out to ~900 m and back."""
    t = (time.time() if t is None else t) - T0
    period = 240.0
    ph = (t % period) / period
    if ph < 0.7:  # loop
        a = ph / 0.7 * 2 * math.pi
        east, north = 260 * math.cos(a) + 120, 160 * math.sin(a) + 60
        de, dn = -260 * math.sin(a), 160 * math.cos(a)
    else:  # out-and-back run to the north-east
        u = (ph - 0.7) / 0.3
        r = 380 + 520 * math.sin(u * math.pi)
        east, north = 380 + r * 0.55 - 380 * 0.55, 60 + r * 0.8 - 380 * 0.8 + 0
        de, dn = (0.55, 0.8) if u < 0.5 else (-0.55, -0.8)
    lat = BASE[0] + north / 111320.0
    lon = BASE[1] + east / (111320.0 * math.cos(math.radians(BASE[0])))
    heading = (math.degrees(math.atan2(de, dn)) + 360) % 360
    dist = math.hypot(east, north)
    brg = (math.degrees(math.atan2(east, north)) + 360) % 360
    return lat, lon, heading, max(dist, 1.0), brg


def outage():
    return (time.time() - T0) % 120 > 112


# ------------------------------------------------------------------ radio model
# MikroTik NetMetal ax: RouterOS v7 "wifi" package, wifi1 = 5 GHz, wifi2 = 2.4 GHz, both linked to the peer.
IFACES = {"wifi1": dict(label="5.8GHz", band="5ghz-ax", p0=-38, n=2.9, freq=5745, width="20/40mhz", rate=573, cutoff=-86),
          "wifi2": dict(label="2.4GHz", band="2ghz-ax", p0=-32, n=2.3, freq=2437, width="20mhz", rate=286, cutoff=-88)}


class Radio:
    def __init__(self, name):
        self.name = name
        self.side = "rover" if name.startswith("Rover") else "base"
        self.counters = {n: [0] * 6 for n in ("ether1", "wifi1", "wifi2")}  # rxB txB rxP txP rxDrop txDrop
        self.packets = {n: [0, 0] for n in IFACES}
        self.last = time.time()
        self.reg_since = {n: time.time() for n in IFACES}
        self.was_up = {n: True for n in IFACES}
        self.lock = threading.Lock()

    def quality(self, iface):
        c = IFACES[iface]
        _, _, _, d, _ = rover_state()
        rssi = c["p0"] - 10 * c["n"] * math.log10(d) / 1.6 + random.gauss(0, 1.5) + (-2 if self.side == "base" else 0)
        up = rssi > c["cutoff"]
        q = max(0.0, min(1.0, (rssi - c["cutoff"]) / 35))
        return rssi, up, q

    def advance(self):
        with self.lock:
            now = time.time()
            dt, self.last = max(0.0, now - self.last), now
            state = {}
            for n in IFACES:
                rssi, up, q = self.quality(n)
                if up and not self.was_up[n]:
                    self.reg_since[n] = now
                self.was_up[n] = up
                state[n] = (rssi, up, q)
            # video rides 5.8 when it's up, telemetry + backup on 2.4
            load = {"wifi1": 6.0 if state["wifi1"][1] else 0.0, "wifi2": 0.6 if state["wifi1"][1] else 3.0}
            for n, (rssi, up, q) in state.items():
                mbps = load[n] * (0.4 + 0.6 * q) if up else 0.0
                down, upl = (0.8, 0.2) if self.side == "base" else (0.2, 0.8)
                rx, tx = mbps * 1e6 / 8 * dt * down, mbps * 1e6 / 8 * dt * upl
                c = self.counters[n]
                c[0] += int(rx); c[1] += int(tx); c[2] += int(rx / 900); c[3] += int(tx / 900)
                c[4] += int(random.random() < (1 - q) * 0.3) * random.randint(1, 4)
                c[5] += int(random.random() < (1 - q) * 0.2)
                self.packets[n][0] += int(tx / 900); self.packets[n][1] += int(rx / 900)
                e = self.counters["ether1"]
                e[0] += int(tx); e[1] += int(rx); e[2] += int(tx / 900); e[3] += int(rx / 900)
            return state

    def handle(self, cmd, attrs):
        st = self.advance()
        if cmd == "/system/identity/print":
            return [{"name": f"MRDT-{self.name}"}]
        if cmd == "/system/resource/print":
            return [{"uptime": f"{int(time.time() - T0 + 86400)}s", "version": "7.16.2 (stable)", "cpu-load": str(random.randint(3, 25)),
                     "free-memory": str(180 * 1048576), "total-memory": str(256 * 1048576), "board-name": "NetMetal ax",
                     "architecture-name": "arm"}]
        if cmd == "/system/routerboard/print":
            return [{"model": "L23UGSR5HaxD2HaxD", "serial-number": "FAKE" + self.name, "current-firmware": "7.16.2"}]
        if cmd == "/system/health/print":
            return [{"name": "voltage", "value": "24.2", "type": "V"}, {"name": "temperature", "value": str(41 + random.randint(0, 3)), "type": "C"}]
        if cmd == "/system/clock/print":
            return [{"time": time.strftime("%H:%M:%S"), "date": time.strftime("%Y-%m-%d")}]
        if cmd == "/interface/print":
            rows = []
            for i, (name, typ) in enumerate((("ether1", "ether"), ("wifi1", "wifi"), ("wifi2", "wifi"), ("bridge", "bridge"))):
                row = {".id": f"*{i+1}", "name": name, "type": typ, "running": "true", "disabled": "false"}
                if "stats" in attrs and name in self.counters:
                    c = self.counters[name]
                    row.update({"rx-byte": str(c[0]), "tx-byte": str(c[1]), "rx-packet": str(c[2]), "tx-packet": str(c[3]),
                                "rx-drop": str(c[4]), "tx-drop": str(c[5]), "tx-queue-drop": "0", "rx-error": "0", "tx-error": "0", "link-downs": "0"})
                rows.append(row)
            return rows
        if cmd == "/interface/monitor-traffic":
            return [{"name": n, "rx-bits-per-second": "0", "tx-bits-per-second": "0", "rx-packets-per-second": "0",
                     "tx-packets-per-second": "0", "rx-drops-per-second": "0", "tx-drops-per-second": "0",
                     "tx-queue-drops-per-second": "0"} for n in attrs.get("interface", "").split(",")]
        if cmd == "/interface/ethernet/monitor":
            return [{"name": "ether1", "status": "link-ok", "rate": "1Gbps", "full-duplex": "true"}]
        if cmd == "/ip/address/print":
            return [{"address": "10.0.0.11/29" if self.side == "rover" else "10.0.0.12/29", "interface": "bridge"}]
        if cmd == "/ip/route/print":
            return [{"dst-address": "0.0.0.0/0", "gateway": "10.0.0.10"}]
        if cmd == "/interface/wifi/print":
            return [{".id": f"*{i+2}", "name": n, "channel.band": c["band"], "channel.frequency": str(c["freq"]),
                     "channel.width": c["width"], "configuration.mode": "ap" if self.side == "base" else "station-bridge",
                     "configuration.ssid": "MRDT-" + c["label"], "disabled": "false", "running": "true"}
                    for i, (n, c) in enumerate(IFACES.items())]
        if cmd == "/interface/wifi/radio/print":
            return [{"radio-mac": "AA:BB:CC:00:10:0" + str(i), "phy-id": str(i), "bands": c["band"]} for i, c in enumerate(IFACES.values())]
        if cmd == "/interface/wifi/registration-table/print":
            if "stats" in attrs:
                raise Trap("unknown parameter stats")
            rows = []
            for n, (rssi, up, q) in st.items():
                if not up:
                    continue
                c = IFACES[n]
                rate = int(c["rate"] * (0.15 + 0.85 * q))
                p = self.packets[n]
                rows.append({".id": f"*{n}", "interface": n, "ssid": "MRDT-" + c["label"],
                             "mac-address": f"AA:BB:CC:00:{n[-1]}0:0" + ("1" if self.side == "base" else "2"),
                             "uptime": f"{int(time.time() - self.reg_since[n])}s", "last-activity": "20ms", "signal": f"{rssi:.0f}",
                             "auth-type": "wpa2-psk", "band": c["band"], "tx-rate": str(rate * 1_000_000),
                             "rx-rate": str(int(rate * 0.9) * 1_000_000), "packets": f"{p[0]},{p[1]}",
                             "bytes": f"{self.counters[n][1]},{self.counters[n][0]}", "authorized": "true"})
            return rows
        if cmd == "/interface/wifi/monitor":
            n = attrs.get("numbers")
            c, (rssi, up, q) = IFACES[n], st[n]
            return [{"state": ("running-ap" if self.side == "base" else "running-station") if up else "searching",
                     "channel": f"{c['freq']}/ax/{'Ce' if '40' in c['width'] else ''}", "registered-peers": "1" if up else "0",
                     "authorized-peers": "1" if up else "0", "tx-power": "25" if n == "wifi1" else "22"}]
        if cmd == "/ping":
            up_any = any(u for _, u, _ in st.values())
            q = max(qq for _, _, qq in st.values())
            n = int(attrs.get("count", "3"))
            rows, got = [], 0
            for i in range(n):
                time.sleep(0.05)
                if up_any and random.random() < 0.7 + 0.3 * q:
                    got += 1
                    ms = 1.2 + (1 - q) * 20 + random.random() * 3
                    rows.append({"seq": str(i), "host": attrs.get("address"), "size": "56", "ttl": "64",
                                 "time": f"{int(ms)}ms{int((ms % 1) * 1000)}us", "sent": str(i + 1), "received": str(got),
                                 "packet-loss": str(int((1 - got / (i + 1)) * 100))})
                else:
                    rows.append({"seq": str(i), "host": attrs.get("address"), "status": "timeout", "sent": str(i + 1),
                                 "received": str(got), "packet-loss": str(int((1 - got / (i + 1)) * 100))})
            return rows
        raise Trap("no such command prefix")


class Trap(Exception):
    pass


# ------------------------------------------------------------------ RouterOS API wire protocol
def enc_len(n):
    if n < 0x80:
        return bytes([n])
    if n < 0x4000:
        return (n | 0x8000).to_bytes(2, "big")
    if n < 0x200000:
        return (n | 0xC00000).to_bytes(3, "big")
    if n < 0x10000000:
        return (n | 0xE0000000).to_bytes(4, "big")
    return b"\xf0" + n.to_bytes(4, "big")


def read_exact(f, n):
    b = f.read(n)
    if len(b) != n:
        raise EOFError
    return b


def read_len(f):
    c = read_exact(f, 1)[0]
    if c & 0x80 == 0:
        return c
    if c & 0xC0 == 0x80:
        return ((c & 0x3F) << 8) + read_exact(f, 1)[0]
    if c & 0xE0 == 0xC0:
        return ((c & 0x1F) << 16) + int.from_bytes(read_exact(f, 2), "big")
    if c & 0xF0 == 0xE0:
        return ((c & 0x0F) << 24) + int.from_bytes(read_exact(f, 3), "big")
    return int.from_bytes(read_exact(f, 4), "big")


def read_sentence(f):
    words = []
    while True:
        n = read_len(f)
        if n == 0:
            return words
        words.append(read_exact(f, n).decode("latin-1"))


def write_sentence(sock, words):
    sock.sendall(b"".join(enc_len(len(w.encode("latin-1"))) + w.encode("latin-1") for w in words) + b"\x00")


def make_handler(radio: Radio):
    class H(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                while True:
                    words = read_sentence(self.rfile)
                    if not words:
                        continue
                    cmd = words[0]
                    attrs = {}
                    for w in words[1:]:
                        if w.startswith("="):
                            k, _, v = w[1:].partition("=")
                            attrs[k] = v
                    if radio.side == "rover" and outage():
                        time.sleep(3)  # rover unreachable: let the monitor's API timeout fire
                        return
                    if cmd == "/login":
                        write_sentence(self.connection, ["!done"])
                        continue
                    try:
                        rows = radio.handle(cmd, attrs)
                        for r in rows:
                            write_sentence(self.connection, ["!re"] + [f"={k}={v}" for k, v in r.items()])
                        write_sentence(self.connection, ["!done"])
                    except Trap as e:
                        write_sentence(self.connection, ["!trap", f"=message={e}"])
                        write_sentence(self.connection, ["!done"])
            except (EOFError, ConnectionError, OSError):
                pass
    return H


class TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


# ------------------------------------------------------------------ Nav board (RoveComm)
def nav_board(port=11000, rate_hz=10.0):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", port))
    sock.setblocking(False)
    subs = set()
    hdr = ">BHHB"  # version, data_id, data_count, data_type
    print(f"Nav board sim on udp 127.0.0.1:{port} (GPS 6100, compass 6102, sats 6103, SignalStack 7100)")
    while True:
        try:
            while True:
                data, addr = sock.recvfrom(2048)
                if len(data) >= 6:
                    _, did, _, _ = struct.unpack(hdr, data[:6])
                    if did == 3:
                        if addr not in subs:
                            print("subscriber", addr)
                        subs.add(addr)
                    elif did == 4:
                        subs.discard(addr)
        except BlockingIOError:
            pass
        lat, lon, heading, dist, brg = rover_state()
        lat += random.gauss(0, 0.3) / 111320
        lon += random.gauss(0, 0.3) / 87800
        gps = struct.pack(hdr, 3, 6100, 8, 7) + struct.pack("!8d", lat, lon, 342.0 + random.gauss(0, 0.3), 0.6, 1.1, 2.0, 3, 0)
        comp = struct.pack(hdr, 3, 6102, 1, 6) + struct.pack("!f", heading)
        sats = struct.pack(hdr, 3, 6103, 1, 1) + struct.pack("!B", 17)
        ant = struct.pack(hdr, 3, 7100, 1, 6) + struct.pack("!f", (brg + random.gauss(0, 3)) % 360)
        for s in list(subs):
            for pkt in (gps, comp, sats, ant):
                try:
                    sock.sendto(pkt, s)
                except OSError:
                    pass
        time.sleep(1 / rate_hz)


def main():
    for name, port in API_PORTS.items():
        srv = TCPServer(("127.0.0.1", port), make_handler(Radio(name)))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"{name:18s} RouterOS API on 127.0.0.1:{port}")
    try:
        nav_board()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
