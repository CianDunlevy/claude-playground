#!/usr/bin/env python3
"""
commute_optimiser.py - rank Queensland localities as places to live by
weekly driving time, subject to a maximum one-way commute to work.

Weekly minutes for a locality =
    sum over destinations of  days_per_week x (time there + time back)
(each trip is treated as a separate return trip from home).

Usage
  export ORS_API_KEY=your_key
  python commute_optimiser.py --max-work-min 25 --dest "Brisbane CBD=-27.4698,153.0251:1" \
      --dest "Surfers Paradise=-28.0023,153.4145:2"
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys
from dataclasses import dataclass
from xml.sax.saxutils import escape

from shapely.geometry import Point, Polygon, shape
from shapely.ops import unary_union

import qld_drive_radius as base

DEFAULT_DESTS = [
    "Brisbane CBD=-27.4698,153.0251:0",
    "Surfers Paradise=-28.0023,153.4145:0",
]
FASTEST_KMH = 110      # used only to size the search area (no road beats this)


@dataclass
class Dest:
    name: str
    point: Point
    days: float


def parse_dest(s: str) -> Dest:
    try:
        name, rest = s.split("=", 1)
        coords, days = rest.rsplit(":", 1)
        lat, lon = map(float, coords.split(","))
        return Dest(name.strip(), Point(lon, lat), float(days))
    except ValueError:
        base.die(f"bad --dest '{s}'. Format: \"Name=LAT,LON:DAYS_PER_WEEK\"")
        raise


# --------------------------------------------------------------------------
# ORS (durations)
# --------------------------------------------------------------------------

def ors_durations(key: str, locs: list, dests: list[Dest]) -> tuple[list, list]:
    """Return (to[i][j], back[i][j]) in minutes; None where unroutable."""
    k = len(dests)
    chunk_n = max(1, min(500, 3000 // k))          # stay under ORS element limits
    to_all, back_all = [], []
    for i in range(0, len(locs), chunk_n):
        chunk = locs[i:i + chunk_n]
        pts = [[l.point.x, l.point.y] for l in chunk] + \
              [[d.point.x, d.point.y] for d in dests]
        src = list(range(len(chunk)))
        dst = list(range(len(chunk), len(chunk) + k))
        for sources, targets, out in ((src, dst, to_all), (dst, src, back_all)):
            m = base.ors_post(f"matrix/{base.ORS_PROFILE}", key, {
                "locations": pts, "sources": sources, "destinations": targets,
                "metrics": ["duration"]})["durations"]
            if out is to_all:
                out.extend([[None if v is None else v / 60 for v in row] for row in m])
            else:  # m is k x n -> transpose to n x k
                out.extend([[None if m[j][c] is None else m[j][c] / 60
                             for j in range(k)] for c in range(len(chunk))])
        print(f"  routed {min(i + len(chunk), len(locs))}/{len(locs)}", file=sys.stderr)
    return to_all, back_all


def ors_time_isochrone(key: str, origin: Point, minutes: float):
    try:
        data = base.ors_post(f"isochrones/{base.ORS_PROFILE}", key, {
            "locations": [[origin.x, origin.y]],
            "range": [minutes * 60], "range_type": "time"})
    except RuntimeError as e:
        print(f"warning: isochrone failed ({e})", file=sys.stderr)
        return None
    geoms = [shape(f["geometry"]) for f in data.get("features", [])]
    return unary_union(geoms) if geoms else None


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def write_kml(path, work_name, work_pt, max_min, iso, dests, ranked):
    k = base.kml_color
    styles = [
        f'<Style id="iso"><LineStyle><color>{k(30,110,255)}</color><width>3</width>'
        f'</LineStyle><PolyStyle><color>{k(30,110,255,60)}</color></PolyStyle></Style>',
        '<Style id="poi"><IconStyle><scale>1.3</scale><Icon><href>http://maps.'
        'google.com/mapfiles/kml/paddle/red-stars.png</href></Icon></IconStyle></Style>',
    ]
    best, worst = (ranked[0].weekly, ranked[-1].weekly) if ranked else (0, 1)
    span = max(worst - best, 1e-9)
    polys, pins = [], []
    for idx, r in enumerate(ranked):
        rgb = base.ramp((r.weekly - best) / span)
        sid = f"s{idx}"
        styles.append(
            f'<Style id="{sid}"><IconStyle><color>{k(*rgb)}</color><scale>0.8</scale>'
            f'<Icon><href>http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png'
            f'</href></Icon></IconStyle><LabelStyle><scale>0.8</scale></LabelStyle>'
            f'<LineStyle><color>{k(*rgb)}</color><width>1.5</width></LineStyle>'
            f'<PolyStyle><color>{k(*rgb,110)}</color></PolyStyle></Style>')
        legs = "".join(f"<br/>{escape(d.name)}: {t:.0f} min there / {b:.0f} back "
                       f"&times; {d.days:g} days" for d, t, b in zip(dests, r.to, r.back)
                       if d.days > 0)
        desc = (f"<b>#{idx+1} {escape(r.loc.name)}</b> ({escape(r.loc.lga)})<br/>"
                f"<b>{r.weekly/60:.1f} h/week</b> driving ({r.weekly:.0f} min)"
                f"<br/>Work one-way: {r.work_min:.0f} min{legs}")
        label = f"#{idx+1} {r.loc.name} ({r.weekly/60:.1f} h/wk)"
        polys.append(base.placemark(label, desc, sid, base.geom_kml(r.loc.geom)))
        pins.append(base.placemark(label, desc, sid,
                    f"<Point><coordinates>{r.loc.point.x:.6f},{r.loc.point.y:.6f},0"
                    f"</coordinates></Point>"))
    pois = [base.placemark(f"Work: {work_name}", "Work location", "poi",
            f"<Point><coordinates>{work_pt.x:.6f},{work_pt.y:.6f},0</coordinates></Point>")]
    for d in dests:
        pois.append(base.placemark(f"{d.name} ({d.days:g} days/wk)", "Destination", "poi",
                    f"<Point><coordinates>{d.point.x:.6f},{d.point.y:.6f},0"
                    f"</coordinates></Point>"))
    body = ["<Folder><name>Work &amp; destinations</name>" + "".join(pois) + "</Folder>"]
    if iso is not None:
        body.append(f"<Folder><name>{max_min:g} min drive from work (free-flow)</name>"
                    + base.placemark(f"{max_min:g} min from work",
                                     "Free-flow drive time, no traffic", "iso",
                                     base.geom_kml(iso)) + "</Folder>")
    body.append(f"<Folder><name>Ranked localities ({len(ranked)})</name>"
                + "".join(polys) + "</Folder>")
    body.append("<Folder><name>Ranked pins</name>" + "".join(pins) + "</Folder>")
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.'
                'opengis.net/kml/2.2"><Document>'
                f"<name>Where to live - work at {escape(work_name)}</name>"
                + "".join(styles) + "".join(body) + "</Document></kml>\n")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

@dataclass
class Ranked:
    loc: object
    work_min: float
    to: list
    back: list
    weekly: float


def main(argv=None):
    ap = argparse.ArgumentParser(description="Rank QLD localities to live in by "
                                 "weekly drive time with a max work commute.")
    ap.add_argument("--work", default="Yatala", help="work locality (default Yatala)")
    ap.add_argument("--work-point", metavar="LAT,LON",
                    help="exact work address point (recommended)")
    ap.add_argument("--work-days", type=float, default=5)
    ap.add_argument("--max-work-min", type=float, required=True,
                    help="max one-way drive to work, minutes")
    ap.add_argument("--dest", action="append", metavar='"NAME=LAT,LON:DAYS"',
                    help="other regular destination; repeatable. Defaults: "
                         "Brisbane CBD and Surfers Paradise at 0 days")
    ap.add_argument("--traffic-factor", type=float, default=1.0,
                    help="multiply ORS free-flow times (e.g. 1.3 for peak hour)")
    ap.add_argument("--top", type=int, default=25, help="rows to print")
    ap.add_argument("-o", "--output", default="where_to_live.kml")
    ap.add_argument("--csv", default="where_to_live.csv")
    ap.add_argument("--api-key", default=os.environ.get("ORS_API_KEY"))
    ap.add_argument("--boundaries-file", help="local QLD locality GeoJSON")
    ap.add_argument("--layer-url")
    ap.add_argument("--no-isochrone", action="store_true")
    a = ap.parse_args(argv)
    if not a.api_key:
        base.die("set ORS_API_KEY (free key: https://openrouteservice.org/dev/#/signup)")

    # Work location and search area: nothing beyond FASTEST_KMH * time can qualify
    radius_km = a.max_work_min / 60 * FASTEST_KMH / a.traffic_factor
    if a.boundaries_file:
        all_locs = base.load_geojson(a.boundaries_file)
        m = [l for l in all_locs if l.name.upper() == a.work.upper()]
        if not m and not a.work_point:
            base.die(f"work locality '{a.work}' not found")
        work_pt = m and max(m, key=lambda l: l.geom.area).point
        if a.work_point:
            lat, lon = map(float, a.work_point.split(","))
            work_pt = Point(lon, lat)
        bb = Polygon.from_bounds(*base.bbox_around(work_pt, radius_km))
        nearby = [l for l in all_locs if l.geom.intersects(bb)]
    else:
        layer = a.layer_url or base.find_locality_layer(base.QSPATIAL_MAPSERVER)
        if a.work_point:
            lat, lon = map(float, a.work_point.split(","))
            work_pt = Point(lon, lat)
        else:
            work_pt = base.fetch_origin_rest(layer, a.work).point
        nearby = base.fetch_nearby_rest(layer, work_pt, radius_km)

    cands = [l for l in nearby if base.haversine_km(work_pt, l.point) <= radius_km]
    dests = [Dest(f"Work ({a.work})", work_pt, a.work_days)] + \
            [parse_dest(s) for s in (a.dest or DEFAULT_DESTS)]
    print(f"{len(cands)} candidate localities within {radius_km:.0f} km of work; "
          f"routing to {len(dests)} destinations ...", file=sys.stderr)

    to, back = ors_durations(a.api_key, cands, dests)
    tf = a.traffic_factor
    ranked, skipped = [], 0
    for loc, t, b in zip(cands, to, back):
        if any(v is None for v in t + b):
            skipped += 1
            continue
        t = [v * tf for v in t]
        b = [v * tf for v in b]
        if t[0] > a.max_work_min:
            continue
        weekly = sum(d.days * (ti + bi) for d, ti, bi in zip(dests, t, b))
        ranked.append(Ranked(loc, t[0], t, b, weekly))
    ranked.sort(key=lambda r: r.weekly)
    if skipped:
        print(f"note: {skipped} localities had unroutable points and were skipped",
              file=sys.stderr)

    iso = None if a.no_isochrone else ors_time_isochrone(
        a.api_key, work_pt, a.max_work_min / tf)
    write_kml(a.output, a.work, work_pt, a.max_work_min, iso, dests, ranked)
    with open(a.csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rank", "locality", "lga", "weekly_hours", "work_oneway_min"] +
                   [f"{d.name} there/back min" for d in dests[1:]])
        for i, r in enumerate(ranked, 1):
            w.writerow([i, r.loc.name, r.loc.lga, f"{r.weekly/60:.2f}", f"{r.work_min:.1f}"]
                       + [f"{t:.0f}/{b:.0f}" for t, b in zip(r.to[1:], r.back[1:])])

    print(f"\n{len(ranked)} localities within {a.max_work_min:g} min of work "
          f"(traffic factor {tf:g}). Best by weekly drive time:\n")
    print(f"  {'#':>3}  {'h/week':>6}  {'work':>5}  locality")
    for i, r in enumerate(ranked[:a.top], 1):
        print(f"  {i:>3}  {r.weekly/60:6.1f}  {r.work_min:4.0f}m  {r.loc.name}"
              + (f" ({r.loc.lga})" if r.loc.lga else ""))
    print(f"\nKML: {a.output}   CSV: {a.csv}")


if __name__ == "__main__":
    try:
        main()
    except base.requests.RequestException as e:
        base.die(f"network error: {e}")
