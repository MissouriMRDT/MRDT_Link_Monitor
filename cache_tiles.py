#!/usr/bin/env python3
"""
Download map tiles for the test area so the dashboard map works with no internet.

Run this once on the base station computer while it still has internet access:

    python cache_tiles.py                  # default: old Miner golf course / Phelps Health, Rolla MO
    python cache_tiles.py --radius-km 2    # bigger detailed area
    python cache_tiles.py --center 37.95,-91.78 --name somewhere_else

Two areas are cached:
  * the field:   --radius-km around --center, at zoom --detail-zooms (default 16-19, ~0.3 m/px at 19)
  * the context: --context-km around --center, at zoom --context-zooms (default 10-15)

Tiles go to ./tiles/<source>/<z>/<x>/<y>.<ext>, and ./tiles/sources.json tells the
dashboard what's available. Re-running only downloads tiles you don't already have.

Sources (pick with --sources):
  esri_imagery       satellite imagery (Esri World Imagery), up to z19
  esri_transport     transparent roads overlay (Esri)
  esri_labels        transparent place-name overlay (Esri)
  usgs_imagery_topo  USGS imagery + topo hybrid, up to z16 (public domain)
  usgs_topo          USGS topographic map, up to z16 (public domain)
Esri layers are free to view with attribution (shown on the map); check Esri's terms if
you plan to redistribute the cached tiles. The USGS layers are public domain.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Phelps Health Hospital, 1000 W 10th St, Rolla MO; the old Miner golf course is around it.
DEFAULT_CENTER = (37.951988, -91.784514)

SOURCES = {
    "esri_imagery": {
        "name": "Satellite (Esri)",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "maxzoom": 19, "overlay": False,
        "attribution": "Imagery &copy; Esri, Maxar, Earthstar Geographics, and the GIS User Community",
    },
    "usgs_imagery_topo": {
        "name": "USGS Imagery + Topo",
        "url": "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryTopo/MapServer/tile/{z}/{y}/{x}",
        "maxzoom": 16, "overlay": False,
        "attribution": "USGS The National Map (public domain)",
    },
    "usgs_topo": {
        "name": "USGS Topo",
        "url": "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}",
        "maxzoom": 16, "overlay": False,
        "attribution": "USGS The National Map (public domain)",
    },
    "esri_transport": {
        "name": "Roads overlay",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}",
        "maxzoom": 19, "overlay": True,
        "attribution": "Roads &copy; Esri",
    },
    "esri_labels": {
        "name": "Labels overlay",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
        "maxzoom": 19, "overlay": True,
        "attribution": "Labels &copy; Esri",
    },
}
DEFAULT_SOURCES = "esri_imagery,esri_transport,esri_labels,usgs_imagery_topo,usgs_topo"
EXT_BY_TYPE = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


def deg2tile(lat, lon, z):
    lat = max(min(lat, 85.05112878), -85.05112878)
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def bbox_around(lat, lon, radius_km):
    dlat = radius_km / 111.32
    dlon = radius_km / (111.32 * math.cos(math.radians(lat)))
    return (lat - dlat, lon - dlon, lat + dlat, lon + dlon)  # south, west, north, east


def tiles_for(bbox, zooms):
    s, w, n, e = bbox
    for z in zooms:
        x0, y0 = deg2tile(n, w, z)
        x1, y1 = deg2tile(s, e, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                yield z, x, y


def parse_zooms(text):
    a, _, b = text.partition("-")
    return list(range(int(a), int(b or a) + 1))


def existing(root: Path, z, x, y):
    d = root / str(z) / str(x)
    for ext in (".jpg", ".png", ".webp"):
        if (d / f"{y}{ext}").is_file():
            return True
    return False


def fetch(url, dest_noext: Path, retries=3, timeout=20.0):
    req = urllib.request.Request(url, headers={"User-Agent": "MRDT-LinkMonitor-TileCache/1.0 (Missouri S&T Mars Rover Design Team)"})
    delay = 1.0
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type", "image/png").split(";")[0].strip().lower()
            if not data:
                raise ValueError("empty tile")
            ext = EXT_BY_TYPE.get(ctype, ".png")
            dest_noext.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest_noext.with_suffix(ext + ".part")
            tmp.write_bytes(data)
            tmp.replace(dest_noext.with_suffix(ext))
            return True, len(data)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return False, f"HTTP {e.code}"  # no tile at this zoom; don't retry
            err = f"HTTP {e.code}"
        except (urllib.error.URLError, OSError, ValueError) as e:
            err = str(e)
        time.sleep(delay)
        delay *= 2
    return False, err


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--center", default=f"{DEFAULT_CENTER[0]},{DEFAULT_CENTER[1]}", help="lat,lon")
    p.add_argument("--radius-km", type=float, default=1.2, help="detailed area radius")
    p.add_argument("--detail-zooms", default="16-19")
    p.add_argument("--context-km", type=float, default=8.0, help="low-detail surrounding area radius")
    p.add_argument("--context-zooms", default="10-15")
    p.add_argument("--sources", default=DEFAULT_SOURCES, help=f"comma list from: {', '.join(SOURCES)}")
    p.add_argument("--tiles-dir", default=str(HERE / "tiles"))
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--dry-run", action="store_true", help="just count tiles")
    p.add_argument("--url-override", help=argparse.SUPPRESS)  # testing: replace the host part of every URL
    args = p.parse_args(argv)

    lat, lon = (float(v) for v in args.center.split(","))
    detail_bbox = bbox_around(lat, lon, args.radius_km)
    context_bbox = bbox_around(lat, lon, args.context_km)
    root = Path(args.tiles_dir)
    root.mkdir(parents=True, exist_ok=True)
    meta_file = root / "sources.json"
    meta = json.loads(meta_file.read_text()) if meta_file.is_file() else {}

    chosen = [s.strip() for s in args.sources.split(",") if s.strip()]
    for s in chosen:
        if s not in SOURCES:
            sys.exit(f"unknown source {s!r}; choose from {', '.join(SOURCES)}")

    grand_total = 0
    for key in chosen:
        src = SOURCES[key]
        detail = [z for z in parse_zooms(args.detail_zooms) if z <= src["maxzoom"]]
        context = [z for z in parse_zooms(args.context_zooms) if z <= src["maxzoom"]]
        jobs = sorted(set(tiles_for(context_bbox, context)) | set(tiles_for(detail_bbox, detail)))
        todo = [j for j in jobs if not existing(root / key, *j)]
        grand_total += len(jobs)
        print(f"{key}: {len(jobs)} tiles (z{min(j[0] for j in jobs)}-{max(j[0] for j in jobs)}), {len(todo)} to download")
        if args.dry_run or not jobs:
            continue

        lock = threading.Lock()
        done = {"ok": 0, "bytes": 0, "fail": 0, "missing": 0}
        t0 = time.time()

        def work(job):
            z, x, y = job
            url = src["url"].format(z=z, x=x, y=y)
            if args.url_override:
                url = args.url_override.rstrip("/") + "/" + key + f"/{z}/{x}/{y}"
            return job, fetch(url, root / key / str(z) / str(x) / str(y))

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(work, j) for j in todo]
            for i, fut in enumerate(as_completed(futures), 1):
                job, (ok, info) = fut.result()
                with lock:
                    if ok:
                        done["ok"] += 1
                        done["bytes"] += info
                    elif str(info).startswith("HTTP 404") or str(info).startswith("HTTP 400"):
                        done["missing"] += 1
                    else:
                        done["fail"] += 1
                        if done["fail"] <= 5:
                            print(f"  failed {job}: {info}")
                if i % 100 == 0 or i == len(todo):
                    print(f"  {i}/{len(todo)}  {done['bytes'] / 1e6:.1f} MB  {time.time() - t0:.0f}s", flush=True)

        zooms_have = sorted(int(z.name) for z in (root / key).iterdir() if z.is_dir() and z.name.isdigit()) if (root / key).is_dir() else []
        if zooms_have:
            meta[key] = {
                "name": src["name"], "overlay": src["overlay"], "attribution": src["attribution"],
                "minzoom": zooms_have[0], "maxzoom": zooms_have[-1],
                "bounds": [[detail_bbox[0], detail_bbox[1]], [detail_bbox[2], detail_bbox[3]]],
                "center": [lat, lon], "cached_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            meta_file.write_text(json.dumps(meta, indent=2))
        print(f"  done: {done['ok']} new, {done['missing']} not available at that zoom, {done['fail']} failed")
        if done["fail"]:
            print("  re-run the script to retry the failed tiles")

    if args.dry_run:
        print(f"total {grand_total} tiles")
    else:
        print(f"Tiles saved in {root.resolve()}")


if __name__ == "__main__":
    main()
