"""
Build the world maps of the leaderboards from static/data/countries-filtered.geojson: same
countries, so every code a trip can have is on them.
Their borders run 12 nautical miles out to sea, so they are cut along the coast.

Source of the coast: Natural Earth's land (public domain):

    https://naciscdn.org/naturalearth/50m/physical/ne_50m_land.zip
    https://naciscdn.org/naturalearth/10m/physical/ne_10m_land.zip (for the tiny countries)

Usage, followed by scripts.build_rail_map:
    python -m scripts.build_country_map ne_50m_land.zip ne_10m_land.zip

Outputs:

static/data/land-squares.json: the land as squares, for the world squares leaderboard.

static/data/countries-simple.json, for a map to zoom into. Each country has its `cc` and the
`bbox` of its largest part.

static/data/countries-map.json, for small pictures, in an Equal Earth projection WIDTH wide:
    {"width", "height", "cropped": height without Antarctica,
     "paths": {cc: SVG path}, "dots": {cc: [x, y]} for those too small to see}
"""
import json
import sys

import geopandas as gpd
import shapely

BORDERS = "static/data/countries-filtered.geojson"
OUT = "static/data/countries-map.json"
OUT_SQUARES = "static/data/land-squares.json"
OUT_GEOJSON = "static/data/countries-simple.json"
EQUAL_EARTH = "EPSG:8857"
WIDTH = 1000
SIMPLIFY = 0.35
MIN_ISLAND = 0.5
MIN_COUNTRY = 6
# Drawn to fit the simplified coast and railway around it: on the sea, with the line through it
HAND_DRAWN = {
    "MC": [(7.412, 43.7312), (7.43, 43.7365), (7.448, 43.743), (7.439, 43.7545),
           (7.425, 43.7485), (7.411, 43.7415), (7.407, 43.735)],
}


def polygons(geom):
    # Twice: cutting can leave multipolygons inside a collection
    return [g for g in shapely.get_parts(shapely.get_parts(geom)) if g.geom_type == "Polygon"]


def ring_path(ring):
    points = [(round(x * 10), round(y * 10)) for x, y in ring.coords[:-1]]
    out, (px, py) = f"M{points[0][0] / 10:g} {points[0][1] / 10:g}l", points[0]
    steps = []
    for x, y in points[1:]:
        if (x, y) != (px, py):
            steps.append(f"{(x - px) / 10:g} {(y - py) / 10:g}")
            px, py = x, y
    return out + " ".join(steps) + "z"


def rounded(coords, digits):
    return [[round(x, digits), round(y, digits)] for x, y in coords]


def fit_in(code, shapes, borders, land):
    """Draw a tiny country with a few straight edges, as simplified for its size as the others are
    for theirs, and adjust those it borders on land so that they meet exactly."""
    true = shapely.intersection(borders[code], land)
    if true.is_empty:
        return
    west, south, east, north = true.bounds
    shape = shapely.make_valid(shapely.simplify(true, max(east - west, north - south) / 14))
    # At the precision it is saved in, so that the hole it leaves in the others is the same
    shape = shapely.Polygon(HAND_DRAWN[code]) if code in HAND_DRAWN else shapely.set_precision(shape, 1e-4)
    # Not of its islets: one may nearly touch a country that is across a strait
    main = max(p.area for p in polygons(true))
    beside = shapely.union_all([p for p in polygons(true) if p.area > main / 20]).buffer(0.0005)
    hosts = [c for c in shapes if c != code and shapes[c].distance(shape) < 0.05
             and shapely.intersection(borders[c], land).intersects(beside)]
    if hosts:
        # What the country leaves around it, and on the coast the land that joins it to the others
        left = shapely.difference(shapely.intersection(shapes[code], land), shape)
        around = shapely.union_all([shapes[c] for c in hosts])
        outside = shapely.difference(shape, shapely.union(around, shapes[code].intersection(land)))
        if code not in HAND_DRAWN and outside.area > shape.area / 20:
            joined = shapely.union(shape, around.intersection(shape.buffer(0.03))).convex_hull
            left = shapely.union(left, shapely.difference(joined, shapely.union(around, shape)))
        for part in polygons(left):
            host = min(hosts, key=lambda c: (round(shapes[c].distance(part), 4), -shapes[c].buffer(1e-4).intersection(part).area))
            shapes[host] = shapely.union(shapes[host], part.buffer(1e-5, join_style="mitre"))
        for host in hosts:
            shapes[host] = shapely.difference(shapes[host], shape)
    shapes[code] = shape


def write_geojson(codes, coast, tiny, borders, detailed_land):
    simplified = shapely.coverage_simplify([shapely.MultiPolygon(polygons(s)) for s in coast], 0.05)
    shapes = dict(zip(codes, simplified))
    for code in tiny:
        fit_in(code, shapes, borders, detailed_land)
    features = []
    for cc, shape in shapes.items():
        parts = polygons(shape)
        largest = max(parts, key=lambda p: p.area)
        # Islands under about 10 km² only weigh the file down, unless the country is made of them
        if cc not in tiny:
            parts = [p for p in parts if p.area > 0.001] or [largest]
        rings = [[rounded(ring.coords, 4) for ring in (p.exterior, *p.interiors)] for p in parts]
        features.append({
            "type": "Feature",
            "properties": {"cc": cc, "bbox": [round(v, 3) for v in largest.bounds]},
            "geometry": {"type": "MultiPolygon", "coordinates": rings},
        })
    with open(OUT_GEOJSON, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection", "features": features}, f, separators=(",", ":"))


def write_squares(land):
    """The 1° squares that are mostly land, as one SVG path, a row of the world to a degree."""
    path = []
    for y in range(180):
        row = shapely.box(range(-180, 180), 89 - y, range(-179, 181), 90 - y)
        is_land = shapely.area(shapely.intersection(row, shapely.intersection(land, shapely.box(-180, 89 - y, 180, 90 - y)))) > 0.4
        x = 0
        while x < 360:
            start = x
            while x < 360 and is_land[x]:
                x += 1
            if x > start:
                path.append(f"M{start} {y}h{x - start}v1h-{x - start}z")
            x += 1
    with open(OUT_SQUARES, "w", encoding="utf-8") as f:
        json.dump({"land": "".join(path)}, f)


def main(land_file, detailed_land_file):
    countries = gpd.read_file(BORDERS)[["countryCode", "geometry"]].dissolve("countryCode")
    borders = dict(zip(countries.index, shapely.make_valid(countries.geometry.values)))
    # Enough detail for the map, and far fewer points to project and cut
    countries.geometry = shapely.make_valid(shapely.coverage_simplify(countries.geometry.values, 0.02))
    land = shapely.union_all(shapely.make_valid(gpd.read_file(land_file).to_crs(4326).geometry.values))
    write_squares(land)
    coast = shapely.intersection(countries.geometry.values, land)
    detailed_land = shapely.union_all(shapely.make_valid(gpd.read_file(detailed_land_file).geometry.values))
    for finer in (shapely.intersection(countries.geometry.values, detailed_land), countries.geometry.values):
        missing = shapely.is_empty(coast)
        coast[missing] = finer[missing]

    shapes = gpd.GeoSeries(coast, index=countries.index, crs=4326).to_crs(EQUAL_EARTH)
    left, _, right, top = shapes.total_bounds
    scale = WIDTH / (right - left)
    shapes = shapes.affine_transform([scale, 0, 0, -scale, -left * scale, top * scale])
    bounds = shapes.bounds

    paths, dots = {}, {}
    simplified = shapely.coverage_simplify(
        [shapely.MultiPolygon(polygons(g)) for g in shapes.values], SIMPLIFY
    )
    for cc, full, geom in zip(shapes.index, shapes.values, simplified):
        if full.area >= MIN_COUNTRY and abs(geom.area / full.area - 1) > 0.1:
            print(f"{cc}: {full.area:.1f} became {geom.area:.1f}")
        # Dots go on the largest part, not between islands
        if full.area < MIN_COUNTRY:
            point = max(polygons(full), key=lambda p: p.area).representative_point()
            dots[cc] = [round(point.x, 1), round(point.y, 1)]
        parts = [p for p in polygons(geom) if p.area >= MIN_ISLAND]
        if parts:
            paths[cc] = "".join(
                ring_path(r) for p in parts for r in (p.exterior, *p.interiors) if shapely.Polygon(r).area >= 0.2
            )

    write_geojson(countries.index, coast, dots, borders, detailed_land)
    result = {
        "width": WIDTH,
        "height": round(bounds.maxy.max()),
        "cropped": round(bounds.maxy.drop("AQ").max()),
        "paths": paths,
        "dots": dots,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(result, f, separators=(",", ":"))
    print(f"{len(paths)} shapes, {len(dots)} dots, {len(json.dumps(result)) // 1000} KB")


if __name__ == "__main__":
    main(*sys.argv[1:3])
