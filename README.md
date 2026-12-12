# MRDT Link Monitor

Logs every performance and connection stat the MikroTik NetMetal ax radios expose over the
RouterOS API, for **both bands (2.4 GHz and 5.8 GHz) and both ends of the link, on the same clock tick**. It tags every sample with the rover's
GPS position from the Nav board over RoveComm, and serves a live dashboard with an offline
satellite map on **port 6969**.

```
base station PC ──API──► base NetMetal ax (10.0.0.12) ~~ 2.4 + 5.8 GHz ~~ rover NetMetal ax (10.0.0.11) ◄──API── (through the link)
        └────RoveComm subscribe────────────────────────────────────────────► Nav board 192.168.2.104
```

Radio IPs and the Nav board IP/data IDs come from the RoveComm manifest (`NetworkDevices` and
`Nav.Telemetry.GPSLatLonAlt`), so they track manifest updates. The manifest still lists the
NetMetals as `Rover2_4GHzRocket` / `Basestation2_4GHzRocket`. The monitor finds every enabled `wifi`
interface on each one and reports each band separately (`Rover2.4GHz`, `Rover5.8GHz`,
`Basestation2.4GHz`, `Basestation5.8GHz`). The 900 MHz Rockets (Ubiquiti airOS) aren't polled.

## Dashboard

*These screenshots use the built-in simulator (`tools/fake_field.py`), not real field data.*

![Dashboard with the rover track on the satellite map and a card for each band](docs/dashboard.jpg)

The track is colored by RSSI or throughput for the radio you pick; gray means that radio had no
signal there. Click any point to see every radio's numbers at that spot. The light theme is easier to read in the sun.

![Light theme with a track point opened, showing RSSI and throughput for each radio](docs/map-light.jpg)

History charts and the event list are below the map:

![History charts for RSSI, throughput, ping and PHY rate, above the list of link events](docs/history-events.jpg)

## Setup (once, with internet)

```bash
# --recurse-submodules is required: it also downloads RoveComm_Python and its manifest.
# GitHub's "Download ZIP" leaves them out, so don't use it.
git clone --recurse-submodules https://github.com/MissouriMRDT/MRDT_Link_Monitor.git
cd MRDT_Link_Monitor

# Already cloned and RoveComm_Python/ is empty? Run this:
#   git submodule update --init --recursive

# Python 3.9+
pip install -r requirements.txt

# RoveComm_Python/ is a submodule on branch sync/rovecomm-20261207-020346. To move to a newer branch:
#   git submodule set-branch --branch <new branch> RoveComm_Python
#   git submodule update --init --remote RoveComm_Python
#   git submodule update --init --recursive
#   then commit .gitmodules and RoveComm_Python

# Download the map for the test area (old Miner golf course next to Phelps Health, Rolla).
# Already downloaded into tiles/ (about 8,600 files, 60 MB). Run it again only to fill gaps or
# use --radius-km to cover more ground.
python cache_tiles.py
```

### Radio prep (each NetMetal ax)

```
/ip service enable api
/ip service set api address=192.168.100.0/24,10.0.0.0/24
/user group add name=monitor policy=api,read,test
/user add name=monitor group=monitor password=CHANGE_ME
```
`test` is needed for the radio-to-radio ping. Also make sure each radio's default gateway is set
(10.0.0.10 for both NetMetals) so it can answer the base station PC.

## Before you drive: go / no-go check

```bash
python link_monitor.py --user monitor --password CHANGE_ME --check
```

Run it with the whole system powered on. It tests both radios, both bands, GPS, the offline map and
the log disk with the same code a session uses, prints PASS / WARN / FAIL with the likely cause, and
ends with READY or NOT READY.

## Run

```bash
python link_monitor.py --user monitor --password CHANGE_ME
# or: set MIKROTIK_USER / MIKROTIK_PASSWORD and run python link_monitor.py
```

Open **http://localhost:6969**. Anyone else on the base station network can open
`http://192.168.100.69:6969`. On Windows, allow Python through the firewall when it asks.

Set the base station location once: click **Set base station**, then click the antenna mast on the
map. You can also pass `--base 37.95,-91.78`. It's saved for next time, and you can drag the marker
to fix it. Distance and bearing from the base station are logged on every row.

**Mark** writes a note with the rover's current position and distance into `events.log`. Use it for
"lost video here", "behind the building", and similar.

## What gets logged (`logs/<date_time>/`)

| file | contents |
|---|---|
| `radio_summary.csv` | one row per radio **per band** per poll: RSSI (+ per-chain), the peer's RSSI of us, SNR, noise floor, CCQ, TX/RX PHY rate, estimated throughput, actual throughput and packets/s (from counters), TX retry %, drops/errors per interval, radio-to-radio ping avg/max/loss, PC-to-radio ping, API RTT, registration uptime, frequency/width, CPU/temp/voltage, **plus rover lat/lon/alt, GPS accuracy, fix, sats, heading, distance and bearing from base, SignalStack antenna heading** |
| `radio_raw.jsonl` | every field of every API reply, every poll (registration table, wireless monitor, interface stats, monitor-traffic, health, resource, ping, ...) |
| `radio_config.jsonl` | identity, RouterOS/firmware version, wireless config, IPs, routes (on connect and every 60 s) |
| `gps.csv` | every Nav packet: GPSLatLonAlt, CompassData, SatelliteCountData, GPSLockError |
| `rovecomm.jsonl` | every RoveComm packet received, decoded by name |
| `events.log` | link up/down, radio reachable/unreachable, marks, warnings |
| `session.json` | the settings and radio list for the run |

Rover and base rows from the same poll share the same `cycle` and `epoch`, so you can join them.
RouterOS v7 `wifi` doesn't report CCQ, SNR, noise floor or per-chain signal, so those columns stay
empty on the NetMetals. The dashboard hides them. Air ping, host ping, CPU and temperature are
per device, so they repeat on both band rows.
Files are flushed every 0.5 s and synced to the disk every 5 s, so a dead laptop battery loses only
the last few seconds. The dashboard's **Logging** indicator turns red if samples stop reaching the disk.

Any 5 GHz channel is labeled `5.8GHz`; the exact channel is in `frequency_mhz`. A band that RouterOS
doesn't report yet is shown under its interface name (e.g. `wifi1`) until the radio comes up.

When the link drops, the rover radio and GPS can't be reached (both are read through the link). Base
station rows keep logging with the last known position; `gps_age_s` says how old it is. On a very slow
link (150 ms+ round trip) rover rows arrive about every 2 s instead of every second.

## Play back a session

```bash
python replay.py                           # newest session in logs/
python replay.py logs/20261212_100149      # a session folder, or a .zip of one
python replay.py <session> --summary       # print the report only
```

Open **http://localhost:6970**. Press play (or Space) to drive the rover along its track at 1x to 120x, or drag
the slider, click a chart, the map track, an outage or an event to jump there. Left / Right move 5 s.
It needs only Python: no radios, no `pip install`, no internet.

The report below the timeline covers:

- **Link quality**: each second is *good* (no pings lost, telemetry arriving), *degraded*, or *lost* (every ping lost).
  Scoring starts when the rover radio first answers, so setup time doesn't count.
- **2.4 vs 5.8 GHz use**: share of data, time linked, time carrying traffic, and airtime. Airtime is traffic / PHY rate.
  The radios don't report retries or channel busy time, so treat it as a minimum.
- **Unused band**: time the link was bad while the other band sat idle at -70 dBm or better.
- **Ping loss by signal**: how weak each band can get before it stops being dependable.

If the base station location wasn't set during the session, pass `--base lat,lon`; otherwise distances are measured from
where the GPS log starts. Use `--bind 0.0.0.0` to let other computers open the page.

## Useful options

| option | default | |
|---|---|---|
| `--interval` | 1.0 | seconds between polls |
| `--links` | 2.4GHz | manifest radio entries to poll (the NetMetal pair is listed as 2.4GHz); every band on them is reported |
| `--event-debounce` | 3 | polls a link must stay up/down before it shows as an event (every poll is in the CSV regardless) |
| `--api-timeout` | 2.0 | seconds before a radio counts as unreachable |
| `--peer-ping-count` | 3 | radio-to-radio pings per poll (0 = off) |
| `--nav-ip` | manifest | Nav board IP override |
| `--check` | | test everything, print pass/fail, exit |
| `--peer-ping-interval-ms` | 250 | gap between radio-to-radio pings; RouterOS counts a slower reply as lost |
| `--rovecomm-udp-port` | 0 | 0 = any free port. Never use 11000 on a PC that also runs the base station software: that software can't talk to the rover without it |
| `--no-rovecomm` | | radio stats only |
| `--radios-file` | | JSON list of radios instead of the manifest |
| `--overlay` | overlay.geojson | optional GeoJSON (test area outline, waypoints) drawn on the map |

`python link_monitor.py -h` lists everything.

## Try it without the rover

```bash
python tools/fake_field.py          # simulated NetMetal ax pair (2.4 + 5.8 GHz) + Nav board on this PC
python link_monitor.py --radios-file tools/fake_radios.json --nav-ip 127.0.0.1 --signalstack-ip 127.0.0.1 \
    --base 37.95040,-91.78780 --log-dir logs_fake
```

## Map tiles

`cache_tiles.py` saves Esri World Imagery (satellite) with roads and labels overlays, plus USGS
imagery and topo layers (public domain). Esri layers are shown with their required attribution.
Switch layers with the stack icon at the top right of the map. Zooming in past the cached detail
just enlarges the last level.
