# qld-drive-radius

Finds every Queensland suburb/locality within a given **road driving distance** of an
origin locality (default **Yatala, QLD**) and exports a Google Earth `.kml` with:

- the shaded **driving-distance isochrone** (blue), which is the area reachable by car within the distance
- each in-range **locality boundary**, coloured from green (near) to red (far)
- a **pin** per locality labelled with its road distance
- the origin pin and boundary (red)

Optionally writes a CSV of the results too.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Get a free OpenRouteService API key at https://openrouteservice.org/dev/#/signup, then:

```bash
export ORS_API_KEY=your_key_here        # Windows: set ORS_API_KEY=your_key_here
```

## Usage

```bash
# Localities within 30 km drive of Yatala
python qld_drive_radius.py --max-km 30

# Different origin, custom output, plus CSV
python qld_drive_radius.py --origin "Beenleigh" --max-km 50 -o beenleigh.kml --csv beenleigh.csv

# Route from an exact address point rather than the locality's interior point
python qld_drive_radius.py --max-km 25 --origin-point -27.7445,153.2205
```

Open the `.kml` in Google Earth (desktop: File → Open; web: Projects → Import KML file).

| Option | Meaning |
|---|---|
| `--origin NAME` | Origin locality (default `Yatala`) |
| `--max-km N` | Max driving distance (required) |
| `-o FILE` | KML output path (default `<Origin>_<N>km.kml`) |
| `--csv FILE` | Also write results as CSV |
| `--api-key KEY` | ORS key (default `$ORS_API_KEY`) |
| `--origin-point LAT,LON` | Exact routing start point |
| `--include-touching` | Also include localities whose boundary only *overlaps* the isochrone |
| `--no-isochrone` | Skip the isochrone polygon |
| `--boundaries-file FILE` | Use a local GeoJSON instead of the web service |
| `--layer-url URL` | Override the ArcGIS locality layer URL |

## How it works

1. **Boundaries:** queries the Queensland Government *Locality boundaries* layer on the
   QSpatial ArcGIS REST service
   (`spatial-gis.information.qld.gov.au/.../AdminBoundariesFramework/MapServer`). The layer
   ID is discovered automatically, so the tool doesn't break if the IDs shift.
2. **Prefilter:** a road distance can never be shorter than the straight-line distance, so only
   localities whose interior point is within `--max-km` in a straight line are routed.
3. **Road distances:** the OpenRouteService Matrix API gives the driving distance from the origin
   to a representative point *inside* each locality.
4. **Isochrone:** the ORS Isochrones API with `range_type=distance` draws the reachable area.
5. A locality counts as **in range** if its road distance is ≤ `--max-km`. If ORS can't route to
   its point (for example, the point is in bushland far from a road), it still counts when that
   point lies inside the isochrone.

## Caveats

- **"Distance to a locality" means distance to one interior point.** Big rural localities can be
  partly in range and still excluded. Use `--include-touching` to catch those.
- The ORS free tier caps distance isochrones at about **120 km** and allows about 40 requests/min
  and 2,000 matrix requests/day. The tool rate-limits itself and retries on HTTP 429.
- If the QSpatial service is down or changes, download *Locality boundaries - Queensland*
  from QSpatial / data.qld.gov.au, convert it to GeoJSON in EPSG:4326 (for example
  `ogr2ogr -t_srs EPSG:4326 qld.geojson Locality_boundaries.shp`) and pass `--boundaries-file qld.geojson`.

## Troubleshooting

- `rejected the API key` means `ORS_API_KEY` is missing or wrong, or the key isn't activated yet.
- `no 'Locality' layer found`: the service moved. The error lists the available layers. Pass `--layer-url`.
- `origin locality ... not found`: check the official spelling (e.g. `Mount Warren Park`, not `Mt Warren Park`).

---

# commute_optimiser.py: where should I live?

Ranks every locality by **total weekly driving time**, keeping only those within
`--max-work-min` minutes (one way) of work.

```
weekly minutes = Σ destinations  days/week × (minutes there + minutes back)
```

```bash
# Work at Yatala 5 days, Brisbane CBD 1 day, Surfers Paradise 2 days, max 25 min to work
python commute_optimiser.py --max-work-min 25 \
  --work-point -27.7445,153.2205 \
  --dest "Brisbane CBD=-27.4698,153.0251:1" \
  --dest "Surfers Paradise=-28.0023,153.4145:2" \
  --traffic-factor 1.3
```

Outputs a ranked table, `where_to_live.csv` (each leg there and back), and `where_to_live.kml`:
localities coloured green (least weekly driving) to red, the reachable-from-work area, and pins for work and each
destination.

| Option | Meaning |
|---|---|
| `--work` / `--work-point LAT,LON` | Work locality (default Yatala) or exact address point. The point is better. |
| `--work-days N` | Days at work per week (default 5) |
| `--max-work-min N` | Max one-way commute (required) |
| `--dest "Name=LAT,LON:DAYS"` | Other regular destination, repeatable. Use the actual place you go, not just "Brisbane". |
| `--traffic-factor F` | Multiplies the routed times. See below. |

**Limitations to know:**
- **No traffic.** OpenRouteService gives free-flow times. M1 peak hour can be 1.5–2× that. Use `--traffic-factor`
  (around 1.3–1.5 if you commute at peak), or sanity-check your top 5 in Google Maps at your real departure time.
- Each trip is a separate return trip from home. Chained trips (work → Brisbane → home) aren't modelled.
- Each locality is represented by one interior point. Within a big suburb, the street matters.
