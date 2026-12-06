"""Aircraft side views (mostly Norebbo drawings), keyed by ICAO type code + variant.

The images and their manifest live in static/images/airframes/, which is NOT in
git: most drawings are licensed (Norebbo), so they are built from the private
trainlog_norebbo repository and copied to the server (see its README). A
checkout without them, or a type that is not drawn, simply shows no drawing.

manifest.json:
    {"version": int,
     "codes":   {"B738": [{"key": "blended", "file": "<stem>", "tags": [...],
                           "credit": "Norebbo"}, ...]},
     "aliases": {"B73X": "B738", ...}}

The first variant of a code is its default. A flight's chosen variant is kept in
trips.material_type_advanced (which only rail trips otherwise use, for their
trainset). Empty means "not specified": the trip shows the default and follows a
later change of default. A stored key, the default's included, is a deliberate
choice and stays as it is.
Each variant has <stem>_up.png (gear up, what is shown) and <stem>_down.png (gear
down, shown on hover), both in the same frame.
"""
import json
import os
import threading
import time

AIR_TYPES = ("air", "helicopter")
STATIC_DIR = "static"
AIRFRAMES_DIR = "images/airframes"
MANIFEST = os.path.join(STATIC_DIR, AIRFRAMES_DIR, "manifest.json")
_TTL_S = 30

_lock = threading.Lock()
_cache = {"checked": 0.0, "mtime": None, "data": None}


def manifest():
    """The parsed manifest, or None when the drawings are not installed."""
    now = time.monotonic()
    if now - _cache["checked"] < _TTL_S:
        return _cache["data"]
    with _lock:
        _cache["checked"] = now
        try:
            mtime = os.stat(MANIFEST).st_mtime
        except OSError:
            _cache.update(mtime=None, data=None)
            return None
        if mtime != _cache["mtime"]:
            try:
                with open(MANIFEST, encoding="utf-8") as f:
                    _cache["data"] = json.load(f)
                _cache["mtime"] = mtime
            except (OSError, ValueError):
                _cache["data"] = None
        return _cache["data"]


def variants(code):
    """The variants drawn for an ICAO code (aliases followed), default first; [] if none."""
    m = manifest()
    code = (code or "").strip().upper()
    if not m or not code:
        return []
    code = m.get("aliases", {}).get(code, code)
    return m.get("codes", {}).get(code, [])


def resolve(code, variant=None):
    """The variant entry to draw for this code: the chosen one if it exists, else the default."""
    vs = variants(code)
    if not vs:
        return None
    for v in vs:
        if variant and v["key"] == variant:
            return v
    return vs[0]


def is_valid_variant(code, variant):
    return any(v["key"] == variant for v in variants(code))


def file_path(code, variant=None, view="up"):
    """Filesystem path of the drawing, or None when the type is not drawn."""
    v = resolve(code, variant)
    if v:
        path = os.path.join(STATIC_DIR, AIRFRAMES_DIR, f"{v['file']}_{view}.png")
        if os.path.exists(path):
            return path
    return None


def url(code, variant=None, view="up"):
    """Static URL of the drawing for templates, or None when the type is not drawn."""
    v = resolve(code, variant)
    if not v:
        return None
    m = manifest() or {}
    return f"/{STATIC_DIR}/{AIRFRAMES_DIR}/{v['file']}_{view}.png?v={m.get('version', 0)}"


def label(v, strings):
    """A variant's tags in words, translated where they are ours ('@freighter')."""
    return " · ".join(
        strings.get(f"airframeTag_{t[1:]}", t[1:]) if t.startswith("@") else t
        for t in v.get("tags", [])
    )


def variant_of(trip_type, material_type_advanced):
    """A flight's chosen variant key (None for other types or when not specified)."""
    if trip_type not in AIR_TYPES:
        return None
    return (material_type_advanced or "").strip() or None


def holds_trainset(trip_type, material_type_advanced):
    """Whether material_type_advanced is a trainset (rail) rather than an aircraft variant."""
    return bool(material_type_advanced) and trip_type not in AIR_TYPES
