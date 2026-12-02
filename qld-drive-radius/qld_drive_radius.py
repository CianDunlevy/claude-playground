#!/usr/bin/env python3
"""
qld_drive_radius.py - find every Queensland suburb/locality within a given
road driving distance of an origin locality, and export a Google Earth KML.

Data sources
  * Locality boundaries: Queensland Government "Locality boundaries" layer,
    served from the QSpatial ArcGIS REST service (or a local GeoJSON file).
  * Road distances + isochrone: OpenRouteService (free API key required).

Usage
  export ORS_API_KEY=your_key
  python qld_drive_radius.py --max-km 30
  python qld_drive_radius.py --origin "Beenleigh" --max-km 50 -o beenleigh.kml
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

import requests
from shapely.geometry import MultiPolygon, Point, Polygon, shape
from shapely.ops import unary_union

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

QSPATIAL_MAPSERVER = (
    "https://spatial-gis.information.qld.gov.au/arcgis/rest/services/"
    "Boundaries/AdminBoundariesFramework/MapServer"
)
ORS_BASE = "https://api.openrouteservice.org/v2"
ORS_PROFILE = "driving-car"

# Candidate attribute names (matched case-insensitively) in the boundary data.
NAME_FIELDS = ("locality", "locality_name", "adminareaname", "name", "suburb")
LGA_FIELDS = ("lga", "lga_name", "lganame", "local_government_area")

# ORS free-tier limits (as published; adjust if your plan differs).
ORS_ISOCHRONE_MAX_KM = 120
ORS_MATRIX_CHUNK = 500          # destinations per matrix request
ORS_MIN_INTERVAL_S = 1.6        # ~40 requests/minute

HTTP = requests.Session()
HTTP.headers["User-Agent"] = "qld-drive-radius/1.0"


@dataclass
class Locality:
    name: str
    lga: str
    geom: Polygon | MultiPolygon
    point: Point = field(init=False)          # routable point inside polygon
    straight_km: float = 0.0
    road_km: float | None = None
    in_isochrone: bool = False

    def __post_init__(self):
        self.point = self.geom.representative_point()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def haversine_km(a: Point, b: Point) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (a.x, a.y, b.x, b.y))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0088 * math.asin(math.sqrt(h))


def bbox_around(p: Point, km: float) -> tuple[float, float, float, float]:
    dlat = km / 110.574
    dlon = km / (111.320 * math.cos(math.radians(p.y)))
    return p.x - dlon, p.y - dlat, p.x + dlon, p.y + dlat


def pick_field(props: dict, candidates: tuple[str, ...]) -> str:
    lower = {k.lower(): k for k in props}
    for c in candidates:
        if c in lower:
            return lower[c]
    return ""


def title(s: str) -> str:
    return " ".join(w.capitalize() for w in str(s).split())


def to_locality(feature: dict) -> Locality | None:
    geom_json = feature.get("geometry")
    if not geom_json:
        return None
    geom = shape(geom_json)
    if not geom.is_valid:
        geom = geom.buffer(0)
    if geom.is_empty or not isinstance(geom, (Polygon, MultiPolygon)):
        return None
    props = feature.get("properties") or {}
    nf, lf = pick_field(props, NAME_FIELDS), pick_field(props, LGA_FIELDS)
    name = title(props.get(nf, "")) if nf else "Unnamed"
    lga = str(props.get(lf, "") or "") if lf else ""
    return Locality(name=name, lga=lga, geom=geom)


# --------------------------------------------------------------------------
# Boundary data (QSpatial ArcGIS REST)
# --------------------------------------------------------------------------

def find_locality_layer(mapserver: str) -> str:
    """Discover the 'Locality' layer URL so we survive layer-ID reshuffles."""
    r = HTTP.get(mapserver, params={"f": "json"}, timeout=60)
    r.raise_for_status()
    layers = r.json().get("layers", [])
    for lyr in layers:
        if "locality" in lyr.get("name", "").lower():
            return f"{mapserver}/{lyr['id']}"
    names = ", ".join(l.get("name", "?") for l in layers)
    die(f"no 'Locality' layer found at {mapserver}. Layers: {names}. "
        "Pass --layer-url explicitly.")
    return ""  # unreachable


def arcgis_query(layer_url: str, **params) -> list[dict]:
    """Paged ArcGIS /query returning GeoJSON features in WGS84."""
    base = {
        "outFields": "*",
        "outSR": 4326,
        "f": "geojson",
        "returnGeometry": "true",
    }
    base.update(params)
    feats, offset, page = [], 0, 1000
    while True:
        q = dict(base, resultOffset=offset, resultRecordCount=page)
        r = HTTP.get(f"{layer_url}/query", params=q, timeout=120)
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            die(f"ArcGIS query failed: {data['error']}")
        batch = data.get("features", [])
        feats.extend(batch)
        more = data.get("exceededTransferLimit") or \
            data.get("properties", {}).get("exceededTransferLimit")
        if not batch or not more:
            break
        offset += len(batch)
    return feats


def fetch_origin_rest(layer_url: str, origin: str) -> Locality:
    # Discover the name field from layer metadata, then do an exact match.
    meta = HTTP.get(layer_url, params={"f": "json"}, timeout=60).json()
    fields = {f["name"].lower(): f["name"] for f in meta.get("fields", [])}
    nf = next((fields[c] for c in NAME_FIELDS if c in fields), None)
    if not nf:
        die(f"can't find a locality-name field in layer fields: {list(fields)}")
    safe = origin.upper().replace("'", "''")
    feats = arcgis_query(layer_url, where=f"UPPER({nf}) = '{safe}'")
    locs = [l for l in map(to_locality, feats) if l]
    if not locs:
        die(f"origin locality '{origin}' not found in Queensland boundaries")
    if len(locs) > 1:  # same name in multiple places - merge isn't right; pick largest
        print(f"warning: {len(locs)} localities named '{origin}', using the largest",
              file=sys.stderr)
    return max(locs, key=lambda l: l.geom.area)


def fetch_nearby_rest(layer_url: str, origin_pt: Point, km: float) -> list[Locality]:
    minx, miny, maxx, maxy = bbox_around(origin_pt, km)
    feats = arcgis_query(
        layer_url,
        where="1=1",
        geometry=f"{minx},{miny},{maxx},{maxy}",
        geometryType="esriGeometryEnvelope",
        inSR=4326,
        spatialRel="esriSpatialRelIntersects",
        maxAllowableOffset=0.0002,   # ~20 m simplification keeps the KML light
    )
    return [l for l in map(to_locality, feats) if l]


# --------------------------------------------------------------------------
# Boundary data (local GeoJSON fallback)
# --------------------------------------------------------------------------

def load_geojson(path: str) -> list[Locality]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [l for l in map(to_locality, data.get("features", [])) if l]


# --------------------------------------------------------------------------
# OpenRouteService
# --------------------------------------------------------------------------

_last_call = 0.0


def ors_post(path: str, key: str, body: dict) -> dict:
    global _last_call
    wait = ORS_MIN_INTERVAL_S - (time.time() - _last_call)
    if wait > 0:
        time.sleep(wait)
    for attempt in range(4):
        _last_call = time.time()
        r = HTTP.post(f"{ORS_BASE}/{path}", json=body, timeout=120,
                      headers={"Authorization": key,
                               "Content-Type": "application/json"})
        if r.status_code == 429:           # rate limited - back off
            time.sleep(15 * (attempt + 1))
            continue
        if r.status_code in (401, 403):
            die("OpenRouteService rejected the API key (HTTP "
                f"{r.status_code}). Check ORS_API_KEY / --api-key.")
        if not r.ok:
            raise RuntimeError(f"ORS {path} HTTP {r.status_code}: {r.text[:300]}")
        return r.json()
    raise RuntimeError(f"ORS {path}: still rate-limited after retries")


def ors_isochrone(key: str, origin: Point, km: float) -> Polygon | MultiPolygon | None:
    if km > ORS_ISOCHRONE_MAX_KM:
        print(f"warning: ORS free tier caps distance isochrones at "
              f"{ORS_ISOCHRONE_MAX_KM} km; trying anyway.", file=sys.stderr)
    try:
        data = ors_post(f"isochrones/{ORS_PROFILE}", key, {
            "locations": [[origin.x, origin.y]],
            "range": [km * 1000],
            "range_type": "distance",
        })
    except RuntimeError as e:
        print(f"warning: isochrone failed, continuing without it ({e})",
              file=sys.stderr)
        return None
    geoms = [shape(f["geometry"]) for f in data.get("features", [])]
    return unary_union(geoms) if geoms else None


def ors_distances(key: str, origin: Point, locs: list[Locality]) -> None:
    """Fill loc.road_km using the ORS matrix endpoint (1 source -> N dests)."""
    for i in range(0, len(locs), ORS_MATRIX_CHUNK):
        chunk = locs[i:i + ORS_MATRIX_CHUNK]
        body = {
            "locations": [[origin.x, origin.y]] +
                         [[l.point.x, l.point.y] for l in chunk],
            "sources": [0],
            "destinations": list(range(1, len(chunk) + 1)),
            "metrics": ["distance"],
            "units": "km",
        }
        row = ors_post(f"matrix/{ORS_PROFILE}", key, body)["distances"][0]
        for loc, d in zip(chunk, row):
            loc.road_km = None if d is None else float(d)
        print(f"  routed {min(i + len(chunk), len(locs))}/{len(locs)}",
              file=sys.stderr)


# --------------------------------------------------------------------------
# KML output
# --------------------------------------------------------------------------

def kml_color(r: int, g: int, b: int, a: int = 255) -> str:
    return f"{a:02x}{b:02x}{g:02x}{r:02x}"   # KML is aabbggrr


def ramp(t: float) -> tuple[int, int, int]:
    """Green (near) -> yellow -> red (far)."""
    t = max(0.0, min(1.0, t))
    if t < 0.5:
        return int(510 * t), 200, 60
    return 255, int(200 * (1 - (t - 0.5) * 2)), 60


def ring_coords(ring) -> str:
    return " ".join(f"{x:.6f},{y:.6f},0" for x, y in ring.coords)


def polygon_kml(p: Polygon) -> str:
    inner = "".join(
        f"<innerBoundaryIs><LinearRing><coordinates>{ring_coords(r)}"
        f"</coordinates></LinearRing></innerBoundaryIs>" for r in p.interiors)
    return (f"<Polygon><tessellate>1</tessellate><outerBoundaryIs><LinearRing>"
            f"<coordinates>{ring_coords(p.exterior)}</coordinates></LinearRing>"
            f"</outerBoundaryIs>{inner}</Polygon>")


def geom_kml(g) -> str:
    if isinstance(g, Polygon):
        return polygon_kml(g)
    parts = [p for p in getattr(g, "geoms", []) if isinstance(p, Polygon)]
    return "<MultiGeometry>" + "".join(polygon_kml(p) for p in parts) + "</MultiGeometry>"


def placemark(name: str, desc: str, style: str, geometry: str,
              visible: bool = True) -> str:
    return (f"<Placemark><name>{escape(name)}</name>"
            f"<visibility>{int(visible)}</visibility>"
            f"<description><![CDATA[{desc}]]></description>"
            f"<styleUrl>#{style}</styleUrl>{geometry}</Placemark>")


def write_kml(path: str, origin: Locality, origin_pt: Point, max_km: float,
              iso, hits: list[Locality]) -> None:
    styles = [
        f'<Style id="iso"><LineStyle><color>{kml_color(30,110,255)}</color>'
        f'<width>3</width></LineStyle><PolyStyle>'
        f'<color>{kml_color(30,110,255,70)}</color></PolyStyle></Style>',
        f'<Style id="origin"><IconStyle><scale>1.4</scale><Icon><href>'
        f'http://maps.google.com/mapfiles/kml/paddle/red-stars.png</href></Icon>'
        f'</IconStyle><LineStyle><color>{kml_color(255,0,0)}</color><width>3'
        f'</width></LineStyle><PolyStyle><fill>0</fill></PolyStyle></Style>',
    ]
    polys, pins = [], []
    for idx, loc in enumerate(hits):
        rgb = ramp((loc.road_km or max_km) / max_km)
        sid = f"loc{idx}"
        styles.append(
            f'<Style id="{sid}"><IconStyle><color>{kml_color(*rgb)}</color>'
            f'<scale>0.8</scale><Icon><href>http://maps.google.com/mapfiles/kml/'
            f'shapes/placemark_circle.png</href></Icon></IconStyle>'
            f'<LabelStyle><scale>0.8</scale></LabelStyle>'
            f'<LineStyle><color>{kml_color(*rgb)}</color><width>1.5</width>'
            f'</LineStyle><PolyStyle><color>{kml_color(*rgb, 110)}</color>'
            f'</PolyStyle></Style>')
        dist = (f"{loc.road_km:.1f} km by road" if loc.road_km is not None
                else "not routable - included because it lies inside the isochrone")
        desc = (f"<b>{escape(loc.name)}</b><br/>LGA: {escape(loc.lga) or '-'}<br/>"
                f"{dist}<br/>Straight line: {loc.straight_km:.1f} km")
        label = f"{loc.name} ({loc.road_km:.1f} km)" if loc.road_km is not None else loc.name
        polys.append(placemark(label, desc, sid, geom_kml(loc.geom)))
        pins.append(placemark(label, desc, sid,
                              f"<Point><coordinates>{loc.point.x:.6f},"
                              f"{loc.point.y:.6f},0</coordinates></Point>"))

    origin_desc = f"Origin locality. Max driving distance {max_km:g} km."
    body = [
        placemark(f"Origin: {origin.name}", origin_desc, "origin",
                  f"<Point><coordinates>{origin_pt.x:.6f},{origin_pt.y:.6f},0"
                  f"</coordinates></Point>"),
        placemark(f"{origin.name} boundary", origin_desc, "origin",
                  geom_kml(origin.geom)),
    ]
    if iso is not None:
        body.append(f"<Folder><name>Driving isochrone ({max_km:g} km)</name>" +
                    placemark(f"{max_km:g} km driving area",
                              "Area reachable by car within the distance "
                              "(OpenRouteService).", "iso", geom_kml(iso)) +
                    "</Folder>")
    body.append(f"<Folder><name>Localities in range ({len(hits)})</name>"
                + "".join(polys) + "</Folder>")
    body.append("<Folder><name>Locality pins</name>" + "".join(pins) + "</Folder>")

    doc = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           f"<name>{escape(origin.name)} - {max_km:g} km drive</name>"
           + "".join(styles) + "".join(body) + "</Document></kml>\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)


def write_csv(path: str, hits: list[Locality]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["locality", "lga", "road_km", "straight_km",
                    "in_isochrone", "lat", "lon"])
        for l in hits:
            w.writerow([l.name, l.lga,
                        "" if l.road_km is None else f"{l.road_km:.2f}",
                        f"{l.straight_km:.2f}", l.in_isochrone,
                        f"{l.point.y:.6f}", f"{l.point.x:.6f}"])


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="List Queensland localities within a road driving "
                    "distance and export a Google Earth KML.")
    ap.add_argument("--origin", default="Yatala",
                    help="origin locality name (default: Yatala)")
    ap.add_argument("--max-km", type=float, required=True,
                    help="maximum driving distance in km")
    ap.add_argument("-o", "--output", help="KML path (default: <origin>_<km>km.kml)")
    ap.add_argument("--csv", help="also write a CSV of results to this path")
    ap.add_argument("--api-key", default=os.environ.get("ORS_API_KEY"),
                    help="OpenRouteService key (default: $ORS_API_KEY)")
    ap.add_argument("--origin-point", metavar="LAT,LON",
                    help="route from this exact point instead of the locality's "
                         "interior point (e.g. your street address)")
    ap.add_argument("--boundaries-file",
                    help="use a local Queensland locality GeoJSON (EPSG:4326) "
                         "instead of the QSpatial web service")
    ap.add_argument("--layer-url",
                    help="explicit ArcGIS layer URL for locality boundaries")
    ap.add_argument("--include-touching", action="store_true",
                    help="also include any locality whose boundary overlaps the "
                         "isochrone, even if its interior point is out of range")
    ap.add_argument("--no-isochrone", action="store_true",
                    help="skip the isochrone polygon request")
    return ap.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    if args.max_km <= 0:
        die("--max-km must be positive")
    if not args.api_key:
        die("no OpenRouteService API key. Get a free one at "
            "https://openrouteservice.org/dev/#/signup and set ORS_API_KEY.")

    # 1. Boundaries + origin
    if args.boundaries_file:
        print(f"Loading boundaries from {args.boundaries_file} ...", file=sys.stderr)
        all_locs = load_geojson(args.boundaries_file)
        matches = [l for l in all_locs if l.name.upper() == args.origin.upper()]
        if not matches:
            die(f"origin '{args.origin}' not found in {args.boundaries_file}")
        origin = max(matches, key=lambda l: l.geom.area)
        origin_pt = origin.point
        if args.origin_point:
            lat, lon = map(float, args.origin_point.split(","))
            origin_pt = Point(lon, lat)
        bb = bbox_around(origin_pt, args.max_km)
        nearby = [l for l in all_locs if l.geom.intersects(
            Polygon.from_bounds(*bb))]
    else:
        layer = args.layer_url or find_locality_layer(QSPATIAL_MAPSERVER)
        print(f"Using locality layer {layer}", file=sys.stderr)
        origin = fetch_origin_rest(layer, args.origin)
        origin_pt = origin.point
        if args.origin_point:
            lat, lon = map(float, args.origin_point.split(","))
            origin_pt = Point(lon, lat)
        nearby = fetch_nearby_rest(layer, origin_pt, args.max_km)

    print(f"Origin: {origin.name} ({origin_pt.y:.5f}, {origin_pt.x:.5f})",
          file=sys.stderr)

    # 2. Straight-line prefilter: road distance can never beat straight line.
    candidates = []
    for l in nearby:
        # skip the origin itself (the web copy may be simplified, so no exact match)
        if l.name.upper() == origin.name.upper() and l.geom.distance(origin.point) < 1e-4:
            continue
        l.straight_km = haversine_km(origin_pt, l.point)
        # --include-touching keeps big localities whose interior point is far
        # but whose edge may still fall inside the driving area
        if l.straight_km <= args.max_km or args.include_touching:
            candidates.append(l)
    print(f"{len(nearby)} localities in search box, {len(candidates)} within "
          f"{args.max_km:g} km straight-line", file=sys.stderr)

    # 3. Routing
    iso = None if args.no_isochrone else ors_isochrone(args.api_key, origin_pt, args.max_km)
    if candidates:
        print("Calculating road distances ...", file=sys.stderr)
        ors_distances(args.api_key, origin_pt, candidates)

    # 4. Classify
    hits = []
    for l in candidates:
        if iso is not None:
            l.in_isochrone = iso.contains(l.point)
        if l.road_km is not None and l.road_km <= args.max_km:
            hits.append(l)
        elif l.road_km is None and l.in_isochrone:
            hits.append(l)            # unroutable point but clearly reachable area
        elif args.include_touching and iso is not None and l.geom.intersects(iso):
            hits.append(l)
    hits.sort(key=lambda l: (l.road_km is None, l.road_km or 0, l.name))

    # 5. Output
    out = args.output or f"{origin.name.replace(' ', '_')}_{args.max_km:g}km.kml"
    write_kml(out, origin, origin_pt, args.max_km, iso, hits)
    if args.csv:
        write_csv(args.csv, hits)

    print(f"\n{len(hits)} localities within {args.max_km:g} km drive of "
          f"{origin.name}:\n")
    for l in hits:
        d = f"{l.road_km:6.1f} km" if l.road_km is not None else "   n/a   "
        print(f"  {d}  {l.name}" + (f"  ({l.lga})" if l.lga else ""))
    print(f"\nKML written to {out}" + (f", CSV to {args.csv}" if args.csv else ""))


if __name__ == "__main__":
    try:
        main()
    except requests.RequestException as e:
        die(f"network error: {e}")
    except KeyboardInterrupt:
        sys.exit(130)
