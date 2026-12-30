"""
Build what the rail coverage leaderboard's map shows on top of the countries, from the networks
its percentages are computed on (country_percent/countries/processed):

static/data/rail-simple.json: all the networks, very simplified.

static/data/regions/<country>.json, for a closer look at each: its regions, or itself if it isn't
split into some, with their `cc` and the `bbox` of their largest part, and its network in more
detail, with `rail`. The networks have no borders, so the regions are put together from Natural Earth's
provinces (public domain), each going to the region with the most track in it:

    https://naciscdn.org/naturalearth/10m/cultural/ne_10m_admin_1_states_provinces.zip

The countries without regions are cut along its coast:

    https://naciscdn.org/naturalearth/10m/physical/ne_10m_land.zip

Those it draws wrong come from OpenStreetMap instead (ODbL), as the answer of
https://overpass-api.de/api/interpreter to:

    [out:json][timeout:170];
    relation["boundary"="administrative"]
      ["ISO3166-2"~"^(KR-[0-9]+|RU-SPE|RU-MOW|RU-MOS|RU-LEN|MX-CMX|IN-CH|IN-MZ|HU-[A-Z]{2})$"];
    out geom;

static/data/countries-simple.json, from scripts.build_country_map, to run first: gets land under
the tracks that its simplified coasts leave in the sea.

Usage, with country codes at the end to only redo their own files:
    python -m scripts.build_rail_map ne_10m_admin_1_states_provinces.zip ne_10m_land.zip overpass.json [FR ...]
"""
import json
import sys
from collections import Counter, defaultdict
from glob import glob
from multiprocessing import Pool
from pathlib import Path

import geopandas as gpd
import numpy as np
import shapely
from PIL import Image, ImageDraw
from scipy import ndimage

NETWORKS = "country_percent/countries/processed/"
BORDERS = "static/data/countries-filtered.geojson"
COUNTRIES = "static/data/countries-simple.json"
OUT_RAIL = "static/data/rail-simple.json"
OUT_REGIONS = "static/data/regions"
# Tracks closer than about twice this many pixels become one line
FATTEN = 3
# Loops smaller than this many pixels are filled in
MIN_LOOP = 80
# Dead ends shorter than this many pixels are left out
MIN_SPUR = 12
# Isolated bits of network shorter than this, in degrees of latitude, are left out
MIN_NETWORK = 0.3
# Countries with less track than this, in degrees, show none in the overview
MIN_TRACK = 0.04
# How far from land, in degrees, a track may run and still have land put under it
COAST = 0.03
# Their regions are the railway's and cover the whole country, provinces without track included
RAILWAY_REGIONS = {"TR"}


# ── Networks ─────────────────────────────────────────────────────────────────

def read_outlines(code):
    """The outlines of a network, which is drawn as ribbons around the tracks."""
    with open(f"{NETWORKS}{code}.geojson", encoding="utf-8") as f:
        shapes = [shapely.geometry.shape(feature["geometry"]) for feature in json.load(f)["features"]]
    return [shapely.get_coordinates(ring) for shape in shapes for polygon in shapely.get_parts(shape)
            for ring in (polygon.exterior, *polygon.interiors)]


def thin(image):
    """Zhang-Suen thinning: down to lines one pixel wide, along the middle."""
    image = np.pad(image, 1)
    while True:
        before = image.sum()
        for step in (0, 1):
            ys, xs = np.nonzero(image)
            ring = [image[ys + dy, xs + dx] for dy, dx in
                    ((-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1))]
            n, _, e, _, s, _, w, _ = ring
            count = np.sum(ring, axis=0)
            turns = np.sum([~a & b for a, b in zip(ring, ring[1:] + ring[:1])], axis=0)
            edge = ~(n & e & s) & ~(e & s & w) if step == 0 else ~(n & e & w) & ~(n & s & w)
            gone = (count >= 2) & (count <= 6) & (turns == 1) & edge
            image[ys[gone], xs[gone]] = False
        if image.sum() == before:
            return image[1:-1, 1:-1]


def trace(image):
    """Lines through the pixels of a thinned image, in pixels, from junction to junction."""
    image = np.pad(image, 1)
    ys, xs = np.nonzero(image)
    links = []
    for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
        linked = image[ys + dy, xs + dx]
        if dy and dx:
            # Not across a corner that is already there
            linked = linked & ~image[ys + dy, xs] & ~image[ys, xs + dx]
        a = np.c_[xs[linked], ys[linked]]
        links.append(np.stack([a, a + (dx, dy)], axis=1))
    links = np.concatenate(links) - 1.0
    return merged(shapely.linestrings(links)) if len(links) else []


def merged(lines):
    return [line for line in shapely.get_parts(shapely.line_merge(shapely.multilinestrings(lines))) if line.length]


def ends_of(lines):
    ends = [(line.coords[0], line.coords[-1]) for line in lines]
    return ends, Counter(end for pair in ends for end in pair)


def connected(lines):
    """For each line, what identifies the group of connected lines it is in."""
    group = {}

    def find(end):
        while group.setdefault(end, end) != end:
            group[end] = group[group[end]]
            end = group[end]
        return end

    ends, _ = ends_of(lines)
    for a, b in ends:
        group[find(a)] = find(b)
    return [find(a) for a, _ in ends]


def without_spurs(lines):
    for _ in range(4):
        ends, uses = ends_of(lines)
        kept = [line for line, (a, b) in zip(lines, ends)
                if line.length >= MIN_SPUR or (uses[a] == 1) == (uses[b] == 1)]
        if len(kept) == len(lines):
            break
        lines = merged(kept)
    return lines


def without_scraps(lines, limit, networks):
    """Without the isolated bits, but for the main one of every network."""
    owner = connected(lines)
    length = Counter()
    for root, line in zip(owner, lines):
        length[root] += line.length
    tree = shapely.STRtree(lines)
    main = {Counter(owner[i] for i in tree.nearest(shapely.points(points))).most_common(1)[0][0] for points in networks}
    return [line for root, line in zip(owner, lines) if length[root] >= limit or root in main]


def smoothed(line, is_end):
    """Even out the steps between pixels. The ends stay, and dead ends get back what thinning
    took off them."""
    points = shapely.get_coordinates(line)
    margin = min(len(points) - 1, 12)
    if margin > 1:
        padded = np.pad(points, ((margin, margin), (0, 0)), mode="reflect", reflect_type="odd")
        points = ndimage.gaussian_filter1d(padded, 3, axis=0)[margin:-margin]
    for first, inner, index in ((0, min(6, len(points) - 1), 0), (-1, -min(7, len(points)), len(points))):
        if is_end[first]:
            way = points[first] - points[inner]
            points = np.insert(points, index, points[first] + way / max(np.hypot(*way), 1e-9) * FATTEN, axis=0)
    return shapely.simplify(shapely.LineString(points), 0.35)


def track(outlines):
    """One line per corridor: the networks painted on a grid, fattened until what runs side by
    side touches, and thinned back to the middle. Returns the lines and the size of a pixel."""
    points = np.concatenate([ring for rings in outlines.values() for ring in rings])
    (west, south), (east, north) = points.min(axis=0), points.max(axis=0)
    extent = max(east - west, north - south)
    size = min(max(extent / 3000, min(0.0015, extent / 60)), 0.01)
    scale = np.array([np.cos(np.radians((south + north) / 2)), -1]) / size
    margin = 4 * FATTEN
    origin = np.array([west, north])

    def to_pixels(coordinates):
        return (coordinates - origin) * scale + margin

    width, height = np.ceil(to_pixels(np.array([east, south])) + margin).astype(int)
    picture = Image.new("1", (int(width), int(height)))
    draw = ImageDraw.Draw(picture)
    for rings in outlines.values():
        for ring in rings:
            corners = [tuple(p) for p in to_pixels(ring)]
            draw.line(corners, fill=1)
            if extent < 0.1:
                # The pixels are finer than the ribbon, whose two sides would make a loop
                draw.polygon(corners, fill=1)
    reach = np.hypot(*np.mgrid[-FATTEN:FATTEN + 1, -FATTEN:FATTEN + 1]) <= FATTEN + 0.3
    fat = ndimage.binary_dilation(np.array(picture), reach)
    holes, _ = ndimage.label(~fat)
    fat |= (np.bincount(holes.ravel()) < MIN_LOOP)[holes]

    lines = without_spurs(trace(thin(fat)))
    if not lines:
        return [], size
    samples = [to_pixels(np.concatenate(rings)[::50]) for rings in outlines.values() if rings]
    lines = without_scraps(lines, MIN_NETWORK / size, samples)
    ends, uses = ends_of(lines)
    lines = [smoothed(line, {0: uses[a] == 1, -1: uses[b] == 1}) for line, (a, b) in zip(lines, ends)]
    return [shapely.transform(line, lambda c: (c - margin) / scale + origin) for line in lines], size


def fit(lines, shapes, others, size):
    """Make tracks and land agree: land goes under the tracks that run along the coast, bridges
    stay, and what leaves the country for good is cut."""
    land = shapely.union_all(shapes)
    network = shapely.multilinestrings(lines)
    out = [p for p in shapely.get_parts(shapely.line_merge(shapely.difference(network, land))) if p.length > 1e-6]
    shore = land.buffer(1e-6)
    kept, coastal = [], []
    # Counted over connected parts, as tracks may branch before they are back on land
    ends, uses = ends_of(out)
    ashore = {end: shore.intersects(shapely.Point(end)) for end in uses}
    owner = connected(out)
    landings = Counter(root for root, end in {(o, e) for o, pair in zip(owner, ends) for e in pair if ashore[e]})
    for part, root, pair in zip(out, owner, ends):
        dead_end = any(uses[end] == 1 and not ashore[end] for end in pair)
        touching = 1 if dead_end else min(landings[root], 2)
        away = shapely.distance(land, shapely.points(shapely.get_coordinates(part.segmentize(size * 2)))).max()
        if away < (COAST if touching == 2 else COAST / 2):
            coastal.append(part)
            kept.append(part)
        elif touching == 2:
            kept.append(part)

    if coastal:
        under = shapely.multilinestrings(coastal)
        around = under.buffer(COAST)
        added = shapely.union(shapely.intersection(land, around), under.buffer(size * 1.5, quad_segs=2))
        added = added.buffer(COAST / 2, quad_segs=2).buffer(-COAST / 2, quad_segs=2)
        added = shapely.difference(shapely.intersection(added, around), shapely.union(land, others))
        shapes = list(shapes)
        for part in polygons(added):
            nearest = int(np.argmin(shapely.distance(shapes, part.representative_point())))
            shapes[nearest] = shapely.union(shapes[nearest], part.buffer(1e-5))
    inside = [p for p in shapely.get_parts(shapely.intersection(network, land)) if p.geom_type == "LineString"]
    return merged(inside + kept) if inside or kept else [], shapes


def rail_features(lines):
    coordinates = [rounded(line.coords, 4) for line in lines]
    return [{"type": "Feature", "properties": {"rail": True},
             "geometry": {"type": "MultiLineString", "coordinates": coordinates[i:i + 500]}}
            for i in range(0, len(coordinates), 500)]


# ── Regions ──────────────────────────────────────────────────────────────────

def polygons(geometry):
    return [p for p in shapely.get_parts(shapely.get_parts(geometry)) if p.geom_type == "Polygon"]


def osm_borders(path):
    with open(path, encoding="utf-8") as f:
        relations = json.load(f)["elements"]
    borders = {}
    for relation in relations:
        area = {}
        for role in ("outer", "inner"):
            lines = [shapely.LineString([(p["lon"], p["lat"]) for p in m["geometry"]])
                     for m in relation["members"] if m["type"] == "way" and m["role"] == role]
            area[role] = shapely.union_all(shapely.get_parts(shapely.polygonize(lines)))
        borders[relation["tags"]["ISO3166-2"]] = shapely.difference(area["outer"], area["inner"])
    return borders


def regions_of(country, provinces, stations, known):
    """{region: geometry}: every province to the region with the most track in it, else to the
    one with its code, else to the one the rest of its Natural Earth region went to. The
    borders of `known` regions are used as they are, up to the coast."""
    tree = shapely.STRtree(provinces.geometry.values)
    owners = {}
    for region, points in stations.items():
        _, hits = tree.query(shapely.points(points), predicate="within")
        for province, n in Counter(hits.tolist()).items():
            owners.setdefault(province, Counter())[region] += n
    chosen = {province: counts.most_common(1)[0][0] for province, counts in owners.items()}
    siblings = defaultdict(Counter)
    for province, region in chosen.items():
        if provinces.region.iloc[province]:
            siblings[provinces.region.iloc[province]][region] += 1
    for i, (code, group) in enumerate(zip(provinces.iso_3166_2, provinces.region)):
        if i not in chosen and code in stations:
            chosen[i] = code
        elif i not in chosen and siblings.get(group):
            chosen[i] = siblings[group].most_common(1)[0][0]
        elif i not in chosen and country in RAILWAY_REGIONS:
            center = provinces.geometry.iloc[i].representative_point().coords[0]
            chosen[i] = min(stations, key=lambda region: np.hypot(*(stations[region] - center).T).min())

    merged = defaultdict(list)
    for province, region in chosen.items():
        merged[region].append(provinces.geometry.iloc[province])
    land = shapely.union_all(provinces.geometry.values)
    taken = shapely.union_all([known[region] for region in stations if region in known])
    result = {}
    for region, points in stations.items():
        if region in known:
            result[region] = shapely.intersection(known[region], land)
        elif region in merged:
            result[region] = shapely.difference(shapely.union_all(merged[region]), taken)
        else:
            print(f"{region}: no province")
            continue
        inside = shapely.contains(result[region], shapely.points(points)).mean()
        if inside < 0.8:
            print(f"{region}: only {inside:.0%} of its track is inside")
    return result


def simplified(shapes, tolerance):
    return list(shapely.coverage_simplify([shapely.MultiPolygon(polygons(s)) for s in shapes], tolerance))


def place_feature(code, shape, smallest, digits):
    parts = polygons(shape)
    largest = max(parts, key=lambda p: p.area)
    return {
        "type": "Feature",
        "properties": {"cc": code, "bbox": [round(v, 3) for v in largest.bounds]},
        "geometry": {"type": "MultiPolygon", "coordinates": [
            [rounded(ring.coords, digits) for ring in (p.exterior, *p.interiors)]
            for p in parts if p.area > smallest or p is largest]},
    }


# ── Files ────────────────────────────────────────────────────────────────────

def rounded(coords, digits):
    return [[round(x, digits), round(y, digits)] for x, y in coords]


def write(path, features):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection", "features": features}, f, separators=(",", ":"))
    print(f"{path}: {Path(path).stat().st_size // 1000} KB")


def build_country(job):
    """(country, lines and shape for the overview). Writes the country's own file."""
    country, codes, shape, neighbours, provinces, known, true_shape = job
    outlines = {code: read_outlines(code) for code in codes}
    lines, size = track(outlines)
    if not lines:
        return country, [], shape
    if provinces is None:
        regions = {country: true_shape}
    else:
        stations = {code: np.concatenate(rings)[::20] for code, rings in outlines.items()}
        if "KR-29" in stations:
            # Too small in Natural Earth, and not in OpenStreetMap: the outline of its tracks
            known["KR-29"] = shapely.MultiPoint(stations["KR-29"]).convex_hull.buffer(0.015)
        regions = regions_of(country, provinces, stations, known)
    own, shapes = fit(lines, simplified(regions.values(), size), shapely.Polygon(), size)
    write(f"{OUT_REGIONS}/{country}.json",
          [place_feature(code, s, 30 * size ** 2, 4) for code, s in zip(regions, shapes)] + rail_features(own))
    tolerance = min(0.005, size * 3)
    coarse = [shapely.simplify(line, tolerance) for line in lines]
    if sum(line.length for line in coarse) < MIN_TRACK:
        return country, [], shape
    coarse, (shape,) = fit(coarse, [shape], neighbours, max(size, tolerance))
    return country, coarse, shape


def main(provinces_file, land_file, osm_file, *only):
    provinces = gpd.read_file(provinces_file)[["iso_a2", "iso_3166_2", "region", "geometry"]]
    provinces.geometry = shapely.make_valid(provinces.geometry.values)
    countries = gpd.read_file(COUNTRIES).set_index("cc").geometry
    countries = countries.set_axis(countries.index)
    countries[:] = shapely.make_valid(countries.values)
    known = osm_borders(osm_file)
    known["CN-HK"] = shapely.union_all(provinces.geometry[provinces.iso_a2 == "HK"].values)

    borders = gpd.read_file(BORDERS).dissolve("countryCode").geometry
    land = shapely.union_all(shapely.make_valid(gpd.read_file(land_file).geometry.values))

    networks = defaultdict(list)
    for path in sorted(glob(NETWORKS + "*.geojson")):
        networks[Path(path).stem.split("-")[0]].append(Path(path).stem)
    jobs = []
    for country, codes in networks.items():
        if only and country not in only:
            continue
        shape = countries[country]
        near = countries[countries.intersects(shapely.box(*shape.bounds).buffer(0.1)) & (countries.index != country)]
        own = true_shape = None
        if codes == [country]:
            true_shape = shapely.intersection(shapely.make_valid(borders[country]), land)
        else:
            own = provinces[provinces.iso_a2.isin([country, "HK"] if country == "CN" else [country])]
        jobs.append((country, codes, shape, shapely.union_all(near.values), own,
                     {code: border for code, border in known.items() if code in codes}, true_shape))

    Path(OUT_REGIONS).mkdir(exist_ok=True)
    # The longest first
    jobs.sort(key=lambda job: -sum(Path(f"{NETWORKS}{code}.geojson").stat().st_size for code in job[1]))
    lines = []
    with Pool(8) as pool:
        for country, own, shape in pool.imap_unordered(build_country, jobs):
            lines += own
            countries[country] = shape
    if not only:
        write(OUT_RAIL, rail_features(lines))
        write(COUNTRIES, [place_feature(code, shape, 0, 4) for code, shape in countries.items()])


if __name__ == "__main__":
    main(*sys.argv[1:])
