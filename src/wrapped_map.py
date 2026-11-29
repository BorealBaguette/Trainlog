"""The Wrapped share card's map: a year of routes on the site's dark map, drawn by Martin.

Same pipeline as the Discord trip cards (src/trip_card.py). The routes come back as a
photo: one, slightly tilted, or, for a year spent in separate places (Norway and the
Basque coast), up to four zoomed-in ones scattered on top of each other instead of one
map of the empty space between them.

Martin is a single, non-concurrent renderer, so the result is kept on disk under the
hash of the routes it shows: a user's card renders once, and again only when their
trips change.
"""

import colorsys
import hashlib
import io
import json
import logging
import math
import os

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from shapely.geometry import MultiLineString
from shapely.ops import linemerge

from py.utils import load_config
from src.trip_card import (
    FONT_FILE, RENDER_TIMEOUT, SCALE, TILE_SIZE,
    _camera, _inverse_mercator_y, _mercator_y, _parts, _simplify, _unwrap,
)
from src.trip_types import TRIP_TYPES

logger = logging.getLogger(__name__)

# The finished image, in px; Martin draws at @2x, so it is asked for half of each photo.
SIZE = (1200, 1000)
CACHE_DIR = "databases/cache/wrapped"
# Bumped whenever the drawing changes, so cached images are redrawn.
VERSION = 8
FLIGHT_TYPES = ("air", "helicopter")
# Martin reads the overlay with actix-web's default body limit, 256 KiB, which is not
# configurable ("413 payload reached size limit"): requests are kept under it.
MAX_PAYLOAD = 250_000

# Routes closer than about this many degrees (~280 km) belong to the same place.
BLOB_CELL = 2.5
# A place with less of the year's ground distance than this gets no photo.
BLOB_MIN_SHARE = 0.02
MAX_BLOBS = 4

# Per number of photos: each one's (centre x, centre y, tilt), and the map's size inside.
# Photos may only overlap on their frames: two touch where the first one's label
# strip runs out of text, three and four sit in a grid with only their corners meeting.
LAYOUTS = {
    1: ((600, 500, -2),),
    2: ((380, 270, -3), (820, 735, 3)),
    3: ((300, 245, -3), (900, 245, 3), (600, 755, -2)),
    4: ((300, 245, -3), (900, 245, 3), (300, 755, 2), (900, 755, -3)),
}
PHOTO = {1: (1100, 880), 2: (680, 420), 3: (540, 360), 4: (540, 360)}
FRAME = 14
LABEL_HEIGHT = 78
PAPER = (250, 248, 244, 255)
INK = (18, 15, 43)


def _bright(hex_colour):
    """The mode's colour, lifted when it would vanish on the dark map (ferry navy, metro blue).

    Lightened in HLS with the saturation kept up: mixing in white instead turns ferry
    navy into the same pastel lavender as cars.
    """
    n = int(hex_colour.lstrip("#"), 16)
    h, l, s = colorsys.rgb_to_hls((n >> 16) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255)
    if l < 0.55:
        # A grey (the black of "other") has no hue to saturate: it just turns light grey.
        l, s = (0.62, max(s, 0.75)) if s > 0.1 else (0.75, s)
    return "#{:02x}{:02x}{:02x}".format(*(round(v * 255) for v in colorsys.hls_to_rgb(h, l, s)))


def _view(centre_lon, centre_lat, zoom, width, height):
    """(west, south, east, north) the camera shows, with a margin."""
    degrees = 360 / (TILE_SIZE * 2**zoom)
    half_x = width * degrees * 0.6
    half_y = height * degrees * 0.6
    centre_y = _mercator_y(centre_lat)
    return (
        centre_lon - half_x, _inverse_mercator_y(centre_y - half_y),
        centre_lon + half_x, _inverse_mercator_y(centre_y + half_y),
    )


def _visible(part, view):
    west, south, east, north = view
    lons = [p[0] for p in part]
    lats = [p[1] for p in part]
    return max(lons) >= west and min(lons) <= east and max(lats) >= south and min(lats) <= north


def _feature(parts, paint):
    return {
        "type": "Feature",
        "geometry": {"type": "MultiLineString", "coordinates": parts},
        "properties": {"line-cap": "round", "line-join": "round", **paint},
    }


def _network(parts, zoom):
    """The routes as the photo can show them, each stretch drawn once.

    Simplified, then snapped to half a pixel at this zoom: below that nothing on
    the image changes. Stretches ridden many times then become identical segments,
    kept once and joined back into lines. A commuter's year shrinks from thousands
    of copies of one line to that line, with nothing visible lost.
    """
    grid = 0.5 * 360 / (TILE_SIZE * 2**zoom)
    digits = max(0, min(9, math.ceil(-math.log10(grid)) + 1))
    segments = set()
    for part in _simplify(parts, zoom):
        points = [(round(round(x / grid) * grid, digits), round(round(y / grid) * grid, digits)) for x, y in part]
        for a, b in zip(points, points[1:]):
            if a != b:
                segments.add((a, b) if a < b else (b, a))
    if not segments:
        return []
    merged = linemerge(MultiLineString(list(segments)))
    lines = merged.geoms if hasattr(merged, "geoms") else [merged]
    return [[[round(x, digits), round(y, digits)] for x, y in line.coords] for line in lines]


def _overlay(lines, zoom, view, casing=True):
    features = []
    for trip_type, parts in sorted(lines, key=lambda line: line[0] not in FLIGHT_TYPES):
        network = _network([p for p in parts if _visible(p, view)], zoom)
        if not network:
            continue
        if trip_type in FLIGHT_TYPES:
            features.append(_feature(network, {"line-color": "#ffffff", "line-opacity": 0.25, "line-width": 1}))
            continue
        colour = _bright((TRIP_TYPES.get(trip_type) or {}).get("colour") or "#52b0fe")
        if casing:
            features.append(_feature(network, {"line-color": "#000000", "line-opacity": 0.55, "line-width": 9}))
        features.append(_feature(network, {"line-color": colour, "line-width": 4.5}))
    return {"type": "FeatureCollection", "features": features}


def _render(lines, framed, size):
    """Martin's drawing of all the lines, framed on `framed`, `size` px; None on failure."""
    config = load_config()["martin"]
    # The label-free copy of the style when there is one: the routes are the picture.
    style = config.get("wrapped_style") or config["style"]
    width, height = size[0] // SCALE, size[1] // SCALE
    camera, centre_lon, centre_lat, zoom = _camera(framed, width, height)
    view = _view(centre_lon, centre_lat, zoom, width, height)

    def body(detail, casing=True):
        return json.dumps(_overlay(lines, detail, view, casing), separators=(",", ":"))

    # Only for years too dense even drawn once per pixel: without the dark casing
    # (every line sent twice), then a zoom level coarser at a time.
    payload, detail = body(zoom), zoom
    while len(payload) > MAX_PAYLOAD and detail > zoom - 4:
        payload = body(detail, casing=False)
        detail -= 1
    url = f"{config['url'].rstrip('/')}/style/{style}/static/{camera}/{width}x{height}@{SCALE}x.png"
    try:
        response = requests.post(
            url, data=payload, headers={"Content-Type": "application/json"}, timeout=RENDER_TIMEOUT
        )
    except requests.RequestException as e:
        logger.warning("Martin unreachable for a Wrapped map: %s", e)
        return None
    if response.status_code != 200:
        logger.warning(
            "Martin refused a Wrapped map: %s %s (%d bytes)", response.status_code, response.text[:200], len(payload)
        )
        return None
    return Image.open(io.BytesIO(response.content)).convert("RGBA")


def _normalise(part):
    """One route, continuous across the antimeridian, starting in [-180, 180).

    Each route on its own: unwrapping a year's routes as one sequence shifted every
    route after a Pacific crossing by 360°, so Europe after a trip to Japan sat in
    another copy of the world and was split into several places.
    """
    line = _unwrap([part])[0]
    shift = 360 * math.floor((line[0][0] + 180) / 360)
    return [[lon - shift, lat] for lon, lat in line]


def _km(part):
    total = 0
    for (lon1, lat1), (lon2, lat2) in zip(part, part[1:]):
        x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
        total += 6371 * math.hypot(x, math.radians(lat2 - lat1))
    return total


def _places(parts):
    """The ground routes grouped by place: [(parts, km)], largest first.

    Every point falls in a coarse grid cell; cells a route runs through, or that
    touch, are one place. A cross-Channel train joins London and Paris, the empty
    North Sea keeps Bergen apart from Bordeaux.
    """
    parent = {}

    def find(cell):
        parent.setdefault(cell, cell)
        while parent[cell] != cell:
            parent[cell] = parent[parent[cell]]
            cell = parent[cell]
        return cell

    def cell_of(lon, lat):
        return (math.floor(lon * math.cos(math.radians(lat)) / BLOB_CELL), math.floor(lat / BLOB_CELL))

    for part in parts:
        cells = [cell_of(lon, lat) for lon, lat in part]
        find(cells[0])
        for a, b in zip(cells, cells[1:]):
            parent[find(a)] = find(b)
    for x, y in list(parent):
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if (x + dx, y + dy) in parent:
                    parent[find((x, y))] = find((x + dx, y + dy))

    groups = {}
    for part in parts:
        group = groups.setdefault(find(cell_of(*part[0])), [[], 0])
        group[0].append(part)
        group[1] += _km(part)
    places = sorted(groups.values(), key=lambda g: -g[1])
    total = sum(km for _, km in places) or 1
    return [(p, km) for p, km in places if km / total >= BLOB_MIN_SHARE][:MAX_BLOBS]


def _photo(image, km, angle):
    """A map as a printed photo: white frame, tilted, its distance written underneath."""
    width, height = image.size
    label = LABEL_HEIGHT if km is not None else FRAME
    photo = Image.new("RGBA", (width + 2 * FRAME, height + FRAME + label), PAPER)
    photo.paste(image, (FRAME, FRAME))
    if km is not None:
        text = f"{round(km):,} km".replace(",", " ")
        ImageDraw.Draw(photo).text(
            (FRAME + 4, height + FRAME + label / 2), text,
            font=ImageFont.truetype(FONT_FILE, 46), fill=INK, anchor="lm",
        )
    return photo.rotate(angle, resample=Image.BICUBIC, expand=True)


def _pile(places, lines):
    """The places' photos scattered on a transparent canvas, each laid on the one before."""
    count = len(places)
    photos = []
    for (parts, km), (cx, cy, angle) in zip(places, LAYOUTS[count]):
        image = _render(lines, parts, PHOTO[count])
        if image is None:
            return None
        # A lone photo needs no distance under it: the card prints the total right below.
        photos.append((_photo(image, km if count > 1 else None, angle), cx, cy))
    canvas = Image.new("RGBA", SIZE, (0, 0, 0, 0))
    for photo, cx, cy in photos:
        x, y = cx - photo.width // 2, cy - photo.height // 2
        shadow = Image.new("RGBA", SIZE, (0, 0, 0, 0))
        shadow.paste((0, 0, 0, 150), (x + 8, y + 14), photo.getchannel("A"))
        canvas = Image.alpha_composite(canvas, shadow.filter(ImageFilter.GaussianBlur(12)))
        canvas.alpha_composite(photo, (x, y))
    return canvas


def render_year_map(layers):
    """Path of a PNG for [(trip_type, GeoJSON geometry)], or None when it cannot be drawn."""
    config = load_config().get("martin", {})
    if not (config.get("url") and config.get("style")):
        return None
    key = hashlib.sha1(json.dumps([VERSION, config.get("wrapped_style"), layers], sort_keys=True).encode()).hexdigest()
    path = os.path.join(CACHE_DIR, f"{key}.png")
    if os.path.exists(path):
        return path

    lines = [(trip_type, [_normalise(p) for p in _parts(geometry) if p]) for trip_type, geometry in layers]
    ground = [p for t, parts in lines if t not in FLIGHT_TYPES for p in parts]
    # Framed on the ground: a single long-haul flight would otherwise shrink a year
    # of train travel to a smudge. Only a year of flights alone is framed on them.
    places = _places(ground) if ground else [([p for _, parts in lines for p in parts], None)]
    if not places or not places[0][0]:
        return None
    image = _pile(places, lines)
    if image is None:
        return None

    os.makedirs(CACHE_DIR, exist_ok=True)
    partial = f"{path}.{os.getpid()}"
    image.save(partial, "PNG")
    os.replace(partial, path)
    return path
