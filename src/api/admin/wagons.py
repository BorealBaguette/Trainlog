import io
import json
import logging
import re
import shlex
import tempfile
import time
from collections import Counter
from pathlib import Path

from flask import Blueprint, jsonify, request
from PIL import Image, UnidentifiedImageError

from src.pg import pg_session
from src.utils import admin_required
from src.wagon_cuts import crop_side, segments, strip_width, suggest_cuts

logger = logging.getLogger(__name__)

wagons_admin_blueprint = Blueprint("admin_wagons", __name__)

_EDITABLE_FIELDS = {"label", "category", "subcategory", "era", "source", "notes",
                    "image_type", "image", "author", "license",
                    "gauge", "updated_on", "image_ext", "px_per_meter", "countries"}
_VALID_IMAGE_TYPES = {"plain", "sides", "sides_L", "sides_R"}
_VALID_IMAGE_EXTS  = {"gif", "png"}
_COL_MAP = {0: "name", 1: "label", 2: "category", 3: "subcategory",
            4: "era", 5: "countries", 6: "uses", 7: "users",
            8: "image_type", 9: "image"}

WAGONS_ROOT   = Path("static/images/wagons").resolve()
CUSTOM_FOLDER = "images/custom"          # relative to WAGONS_ROOT, stored in DB

# Sentinel stored in wagons.license for drawings licensed directly to Trainlog
# (mirrored by TRAINLOG_LICENSE in static/js/wagon_img.js).
TRAINLOG_LICENSE = "TRAINLOG_LICENSED"


_USAGE_TTL = 300          # seconds; the admin table re-queries on every page change
_usage_cache: dict = {"at": 0.0, "counts": {}, "users": {}, "sets": {},
                      "countries": {}}


def _trip_countries(value) -> set:
    """Country codes of a trip, from the {"CC": metres} map stored on trips.countries."""
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return set()
    if not isinstance(parsed, dict):
        return set()
    # Region-level keys ("CN-11") still count for their country.
    return {cc.split("-")[0].upper() for cc in parsed if isinstance(cc, str) and cc}


def _wagon_usage() -> tuple[dict[str, int], dict[str, set], dict[str, int],
                            dict[str, Counter]]:
    """
    Trips using each wagon, keyed by wagon name, plus the distinct users those trips
    belong to, how many saved trainsets contain it, and how many of those trips ran
    in each country.

    The users come back as sets, not counts, so that callers grouping several wagons
    together (the artist leaderboard) can union them instead of double-counting.

    There is no foreign key to follow: trips.material_type_advanced holds either an
    inline JSON array of units, a composite {"trainsets": [names]}, or a bare trainset
    name. Rather than cast that column to jsonb in SQL — one malformed row would abort
    the whole query — group the distinct values, then parse them in Python where a bad
    value can be skipped. Distinct compositions are far fewer than trips, so this stays
    cheap, and the result is cached for a few minutes.
    """
    now = time.time()
    if now - _usage_cache["at"] < _USAGE_TTL:
        return (_usage_cache["counts"], _usage_cache["users"],
                _usage_cache["sets"], _usage_cache["countries"])

    counts: Counter = Counter()
    user_sets: dict[str, set] = {}
    wagon_countries: dict[str, Counter] = {}
    try:
        with pg_session() as pg:
            sets = {}
            for r in pg.execute("SELECT name, units_json FROM trainsets").fetchall():
                try:
                    units = json.loads(r["units_json"] or "[]")
                except (TypeError, ValueError):
                    continue
                names = [u.get("name") for u in units if isinstance(u, dict) and u.get("name")]
                # Names collide between personal and public sets; union them rather
                # than guessing which one a given trip meant.
                sets.setdefault(r["name"], set()).update(names)

            # Grouped by (composition, user, countries) rather than just
            # composition, so a composition's trip count, its distinct-user count
            # and the countries it ran in can all be derived without re-scanning
            # the trips table.
            rows = pg.execute(
                """
                SELECT material_type_advanced AS mta, user_id, countries,
                       COUNT(*) AS n
                FROM trips
                WHERE material_type_advanced IS NOT NULL AND material_type_advanced <> ''
                GROUP BY material_type_advanced, user_id, countries
                """
            ).fetchall()

        for row in rows:
            value, user_id, n = (row["mta"] or "").strip(), row["user_id"], row["n"]
            names: set[str] = set()
            if value.startswith("["):
                try:
                    names = {u.get("name") for u in json.loads(value)
                             if isinstance(u, dict) and u.get("name")}
                except (TypeError, ValueError):
                    continue
            elif value.startswith("{"):
                try:
                    for set_name in json.loads(value).get("trainsets") or []:
                        names |= sets.get(set_name, set())
                except (TypeError, ValueError, AttributeError):
                    continue
            else:
                names = sets.get(value, set())

            ccs = _trip_countries(row["countries"])
            for wagon in names:
                counts[wagon] += n
                user_sets.setdefault(wagon, set()).add(user_id)
                if ccs:
                    wagon_countries.setdefault(wagon, Counter()).update(
                        dict.fromkeys(ccs, n)
                    )
    except Exception as e:                        # never break the listing over a stat
        logger.warning("wagon usage count failed: %s", e)
        return (_usage_cache["counts"], _usage_cache["users"],
                _usage_cache["sets"], _usage_cache["countries"])

    set_counts: Counter = Counter()
    for names in sets.values():
        set_counts.update(names)
    _usage_cache.update(at=now, counts=dict(counts), users=user_sets,
                        sets=dict(set_counts), countries=wagon_countries)
    return (_usage_cache["counts"], _usage_cache["users"],
            _usage_cache["sets"], _usage_cache["countries"])


def _sanitize_name(label: str) -> str:
    """Convert a display label into a safe filename/PK component."""
    return re.sub(r"[^\w.-]+", "_", label).strip("_") or "wagon"


def _unique_name(pg, base: str) -> str:
    """Return base or base_2, base_3 … to avoid PK collision."""
    rows = pg.execute(
        "SELECT name FROM wagons WHERE name = :b OR name LIKE :p",
        {"b": base, "p": f"{base}_%"},
    ).fetchall()
    existing = {r["name"] for r in rows}
    if base not in existing:
        return base
    counter = 2
    while f"{base}_{counter}" in existing:
        counter += 1
    return f"{base}_{counter}"


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _detect_ext(f) -> str:
    """Sniff an uploaded image's format from its magic bytes; return 'gif' or 'png'."""
    header = f.read(8)
    f.seek(0)
    if header[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if header[:8] == _PNG_MAGIC:
        return "png"
    raise ValueError("not a valid GIF or PNG file")


_MAX_PIXELS = 20_000_000


def _reencode(data: bytes, ext: str) -> bytes:
    """
    Rebuild the image from its pixels alone, so whatever else the uploaded file
    carried (trailing data, metadata, a second format hidden in it) never reaches
    the users who download it. Only the first frame of an animated GIF is kept.
    """
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > _MAX_PIXELS:
                raise ValueError("image is too large")
            frame = im.copy()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError("not a valid GIF or PNG file")
    transparency = frame.info.get("transparency")
    frame.info = {}
    out = io.BytesIO()
    frame.save(out, format=ext.upper(),
               **({"transparency": transparency} if transparency is not None else {}))
    return out.getvalue()


def _save_image(f, rel_path_noext: str) -> str:
    """Validate, re-encode and save an uploaded GIF/PNG under WAGONS_ROOT, appending
    the detected extension to rel_path_noext. Returns the extension ('gif' | 'png')."""
    ext = _detect_ext(f)
    data = _reencode(f.read(), ext)
    rel_path = f"{rel_path_noext}.{ext}"
    target = (WAGONS_ROOT / rel_path).resolve()
    target.relative_to(WAGONS_ROOT)          # path-traversal guard
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return ext


@wagons_admin_blueprint.route("", methods=["GET"])
@admin_required("vehicles_admin")
def list_wagons():
    draw   = request.args.get("draw",   1,   type=int)
    start  = request.args.get("start",  0,   type=int)
    length = request.args.get("length", 25,  type=int)
    search = request.args.get("search[value]", "").strip()

    order_col = _COL_MAP.get(request.args.get("order[0][column]", 0, type=int), "label")
    order_dir = "ASC" if request.args.get("order[0][dir]", "asc") == "asc" else "DESC"

    # Must run before the session below opens — pg_session() refuses to nest.
    usage, usage_users, _, _ = _wagon_usage()

    with pg_session() as pg:
        total = pg.execute("SELECT COUNT(*) FROM wagons").scalar()

        if search:
            try:
                terms = [t.strip() for t in shlex.split(search) if t.strip()]
            except ValueError:
                terms = search.split()
            # Text fields searched with ILIKE; gauge cast to text for numeric match
            _text_fields = ["label", "category", "subcategory", "notes",
                            "name", "image", "era", "source", "author", "license",
                            "countries"]
            _field_exprs = [f"{f} ILIKE :t{{i}}" for f in _text_fields] + \
                           ["gauge::text ILIKE :t{i}"]
            qparams = {"limit": length, "offset": start}
            term_clauses = []
            for i, term in enumerate(terms):
                qparams[f"t{i}"] = f"%{term}%"
                exprs = [e.format(i=i) for e in _field_exprs]
                term_clauses.append("(" + " OR ".join(exprs) + ")")
            where    = "WHERE " + " AND ".join(term_clauses)
            filtered = pg.execute(
                f"SELECT COUNT(*) FROM wagons {where}", qparams
            ).scalar()
        else:
            where    = ""
            filtered = total
            qparams  = {"limit": length, "offset": start}

        # Usage counts live in Python (see _wagon_usage), so they are fed back in as
        # parallel arrays and joined — that keeps sorting by popularity in SQL, which
        # server-side paging requires. Users are keyed the same way, off the same
        # wagon-name list, since every wagon with a trip count also has a user count.
        qparams["u_names"]  = list(usage.keys())
        qparams["u_counts"] = list(usage.values())
        qparams["u_users"]  = [len(usage_users.get(n, ())) for n in usage]

        data = [dict(r) for r in pg.execute(
            f"""
            SELECT name, label, category, subcategory, era, image, notes,
                   source, image_type, image_ext, px_per_meter,
                   author, license, gauge, countries,
                   COALESCE(u.ucount, 0) AS uses,
                   COALESCE(u.ausers, 0) AS users
            FROM wagons
            LEFT JOIN unnest(CAST(:u_names AS text[]), CAST(:u_counts AS bigint[]),
                             CAST(:u_users AS bigint[]))
                   AS u(uname, ucount, ausers) ON u.uname = wagons.name
            {where}
            ORDER BY {order_col} {order_dir} NULLS LAST
            LIMIT :limit OFFSET :offset
            """,
            qparams,
        )]

    return jsonify({"draw": draw, "recordsTotal": total,
                    "recordsFiltered": filtered, "data": data})


def clean_updates(data: dict) -> dict:
    """The editable fields of `data`, validated and coerced; raises ValueError."""
    updates = {k: v for k, v in data.items() if k in _EDITABLE_FIELDS}
    if not updates:
        raise ValueError("no valid fields")

    if "image_type" in updates and updates["image_type"] not in _VALID_IMAGE_TYPES:
        raise ValueError("invalid image_type")

    if "image_ext" in updates and updates["image_ext"] not in _VALID_IMAGE_EXTS:
        raise ValueError("invalid image_ext")

    if "gauge" in updates:
        g = updates["gauge"]
        if g == "" or g is None:
            updates["gauge"] = None
        else:
            try:
                updates["gauge"] = int(g)
            except (ValueError, TypeError):
                raise ValueError("gauge must be an integer")

    if "px_per_meter" in updates:
        p = updates["px_per_meter"]
        if p == "" or p is None:
            updates["px_per_meter"] = None
        else:
            try:
                updates["px_per_meter"] = float(p)
            except (ValueError, TypeError):
                raise ValueError("px_per_meter must be a number")
            if updates["px_per_meter"] <= 0:
                raise ValueError("px_per_meter must be positive")

    # Coerce empty strings → NULL for text fields
    for k, v in updates.items():
        if k != "gauge" and isinstance(v, str) and v.strip() == "":
            updates[k] = None
    return updates


def apply_updates(wname: str, updates: dict) -> bool:
    """Write already-cleaned updates; False if the wagon does not exist."""
    with pg_session() as pg:
        if not pg.execute("SELECT 1 FROM wagons WHERE name = :n", {"n": wname}).fetchone():
            return False
        sets = ", ".join(f"{k} = :{k}" for k in updates)
        pg.execute(f"UPDATE wagons SET {sets} WHERE name = :_name",
                   {**updates, "_name": wname})
    return True


@wagons_admin_blueprint.route("<string:wname>", methods=["PUT"])
@admin_required("vehicles_admin")
def update_wagon(wname: str):
    """Bulk-update any editable fields from a JSON body."""
    try:
        updates = clean_updates(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not apply_updates(wname, updates):
        return jsonify({"error": "not found"}), 404
    return "", 204


@wagons_admin_blueprint.route("<string:wname>/<field>", methods=["PUT"])
@admin_required("vehicles_admin")
def update_wagon_field(wname: str, field: str):
    if field not in _EDITABLE_FIELDS:
        return jsonify({"error": "invalid field"}), 400

    value = request.get_data(as_text=True).strip()

    if field == "image_type" and value not in _VALID_IMAGE_TYPES:
        return jsonify({"error": "invalid image_type"}), 400

    if field == "image_ext" and value not in _VALID_IMAGE_EXTS:
        return jsonify({"error": "invalid image_ext"}), 400

    new_value = value or None
    if field == "px_per_meter" and new_value is not None:
        try:
            new_value = float(new_value)
        except (ValueError, TypeError):
            return jsonify({"error": "px_per_meter must be a number"}), 400
        if new_value <= 0:
            return jsonify({"error": "px_per_meter must be positive"}), 400

    with pg_session() as pg:
        if not pg.execute("SELECT 1 FROM wagons WHERE name = :n", {"n": wname}).fetchone():
            return jsonify({"error": "not found"}), 404
        pg.execute(
            f"UPDATE wagons SET {field} = :value WHERE name = :n",
            {"value": new_value, "n": wname},
        )

    return "", 204


def replace_image(wname: str, side: str, f) -> dict:
    """Replace one view ('', 'L' or 'R') of an existing wagon; raises LookupError if
    there is no such wagon, ValueError for a bad file or a wagon with no image path."""
    with pg_session() as pg:
        row = pg.execute(
            "SELECT image FROM wagons WHERE name = :n", {"n": wname}
        ).fetchone()
    if not row:
        raise LookupError("not found")
    image_path = row["image"]
    if not image_path:
        raise ValueError("wagon has no image path — set one first")

    rel_noext = f"{image_path}_L" if side == "L" else \
                f"{image_path}_R" if side == "R" else \
                image_path
    ext = _save_image(f, rel_noext)

    with pg_session() as pg:
        pg.execute(
            "UPDATE wagons SET image_ext = :e WHERE name = :n",
            {"e": ext, "n": wname},
        )
    return {"saved": f"{rel_noext}.{ext}", "image_ext": ext}


@wagons_admin_blueprint.route("<string:wname>/image-file", methods=["POST"])
@admin_required("vehicles_admin")
def upload_wagon_image(wname: str):
    """Replace an existing wagon's image file(s).
    Form fields: file (required), side ('', 'L', or 'R').
    """
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "file required"}), 400
    try:
        saved = replace_image(wname, request.form.get("side", "").strip().upper(), f)
    except LookupError:
        return jsonify({"error": "not found"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(saved), 200


_SIDE_LABEL = {"_L": "L view", "_R": "R view"}


def _uploaded_sides(image_type: str) -> list[tuple[str, object]]:
    """
    The uploaded file(s) for this image type, as (filename suffix, FileStorage).

    'sides' takes one file per view and either may be omitted; the other types take a
    single file under 'file'. Empty slots are dropped, so the result may be empty.
    """
    if image_type == "sides":
        pairs = [("_L", request.files.get("file_l")), ("_R", request.files.get("file_r"))]
    else:
        suffix = {"sides_L": "_L", "sides_R": "_R"}.get(image_type, "")
        pairs = [(suffix, request.files.get("file"))]
    return [(sfx, f) for sfx, f in pairs if f and f.filename]


# Free-text columns whose values repeat across wagons, so the form can offer what
# is already in the catalogue. Fixed tuple — these names are interpolated into SQL.
_SUGGEST_FIELDS = ("category", "subcategory", "era", "author", "license",
                   "source", "gauge")


@wagons_admin_blueprint.route("suggestions", methods=["GET"])
@admin_required("vehicles_admin")
def wagon_suggestions():
    """
    Existing values for each repeatable field, most-used first.

    Typing these by hand splits the catalogue on a single character — the wagon-artist
    leaderboard ranked "Paul Nikolic (niko1266)" and "Paul Nikolik (Niko1266)" as two
    different people — so the form offers what is already there instead.
    """
    out = {}
    with pg_session() as pg:
        for field in _SUGGEST_FIELDS:
            rows = pg.execute(
                f"""SELECT {field}::text AS value, COUNT(*) AS n
                    FROM wagons
                    WHERE {field} IS NOT NULL AND {field}::text <> ''
                    GROUP BY 1
                    ORDER BY n DESC, 1"""
            ).fetchall()
            if field == "author":
                # One drawing can credit several people, stored comma-separated;
                # suggest the individuals, not the combinations.
                counts: Counter = Counter()
                for row in rows:
                    for part in row["value"].split(","):
                        part = part.strip()
                        if part:
                            counts[part] += row["n"]
                out[field] = [v for v, _ in counts.most_common()]
            else:
                # The Trainlog sentinel has its own checkbox; nobody should type it.
                out[field] = [r["value"] for r in rows
                              if r["value"] != TRAINLOG_LICENSE]
    return jsonify(out)


@wagons_admin_blueprint.route("suggest-cuts", methods=["POST"])
@admin_required("vehicles_admin")
def suggest_wagon_cuts():
    """
    Propose where an uploaded multi-car strip can be split into individual cars.

    Nothing is stored: the file is analysed in a temp directory and thrown away. The
    admin edits the suggestion in the browser and the real crop happens at create
    time, from the same file uploaded again.
    """
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "file required"}), 400
    try:
        ext = _detect_ext(f)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"strip.{ext}"
        f.save(str(path))
        try:
            cuts = suggest_cuts(path)
            width = strip_width(path)
        except Exception as e:                       # a corrupt but well-signed file
            logger.warning("cut suggestion failed: %s", e)
            return jsonify({"error": "could not read that image"}), 400

    return jsonify({"width": width, "cuts": cuts})


def _create_split(base_fields: dict, image_type: str, cuts: list[int],
                  units: list[dict]):
    """
    Create one wagon per car of a multi-car strip.

    The uploaded file(s) are cut at `cuts` and each slice is saved under its own
    car's name. All the catalogue fields other than name and label are shared — one
    strip is one set of vehicles, drawn by one author under one licence.

    An R view is the same set seen from the other side, so car *i* sits at the
    mirrored x-range in it — but only when an L view was uploaded to define the
    order. An R-only upload is cut as it is drawn.
    """
    if not all(isinstance(u, dict) for u in units):
        return jsonify({"error": "each car must be an object"}), 400

    sides = _uploaded_sides(image_type)
    if not sides:
        return jsonify({"error": "splitting a strip needs an uploaded image"}), 400

    with tempfile.TemporaryDirectory() as tmp:
        staged = []
        for suffix, f in sides:
            try:
                ext = _detect_ext(f)
            except ValueError as e:
                return jsonify({"error": f"{_SIDE_LABEL.get(suffix, 'file')}: {e}"}), 400
            path = Path(tmp) / f"src{suffix or '_P'}.{ext}"
            f.save(str(path))
            staged.append((suffix, path, ext))

        widths = {strip_width(p) for _, p, _ in staged}
        if len(widths) > 1:
            return jsonify({"error": "the L and R views must have the same width to "
                                     "be cut at the same positions"}), 400
        width = widths.pop()

        if any(not 0 < c < width for c in cuts):
            return jsonify({"error": "cut positions must lie inside the image"}), 400
        spans = segments(cuts, width)
        if len(units) != len(spans):
            return jsonify({
                "error": f"expected {len(spans)} car(s), got {len(units)}"
            }), 400

        names = [_sanitize_name((u.get("name") or "").strip()) for u in units]
        if any(not n for n in names) or len(set(names)) != len(names):
            return jsonify({"error": "each car needs a distinct name"}), 400

        with pg_session() as pg:
            taken = pg.execute(
                "SELECT name FROM wagons WHERE name = ANY(:names)", {"names": names}
            ).fetchall()
        if taken:
            return jsonify(
                {"error": "already exists: " + ", ".join(r["name"] for r in taken)}
            ), 409

        mirror_r = any(sfx == "_L" for sfx, _, _ in staged)
        rows = []
        for i, (x0, x1) in enumerate(spans):
            image_path = f"{CUSTOM_FOLDER}/{names[i]}"
            image_ext = "gif"
            for suffix, src, ext in staged:
                dest = WAGONS_ROOT / f"{image_path}{suffix}.{ext}"
                dest.resolve().relative_to(WAGONS_ROOT)      # path-traversal guard
                crop_side(src, dest, x0, x1,
                          mirror_box=(suffix == "_R" and mirror_r))
                image_ext = ext
            rows.append({
                **base_fields,
                "name": names[i],
                "label": (units[i].get("label") or "").strip() or names[i],
                "image": image_path,
                "image_type": image_type,
                "image_ext": image_ext,
            })

    with pg_session() as pg:
        for row in rows:
            pg.execute(
                """
                INSERT INTO wagons (category, subcategory, label, era, image, name,
                                    notes, image_type, image_ext, px_per_meter, author,
                                    license, gauge, countries)
                VALUES (:category, :subcategory, :label, :era, :image, :name,
                        :notes, :image_type, :image_ext, :px_per_meter, :author,
                        :license, :gauge, :countries)
                """,
                row,
            )

    return jsonify({"name": rows[0]["name"], "label": rows[0]["label"],
                    "created": [r["name"] for r in rows]}), 201


@wagons_admin_blueprint.route("", methods=["POST"])
@admin_required("vehicles_admin")
def create_wagon():
    """Create a wagon from multipart form data (image upload included)."""
    label      = (request.form.get("label")      or "").strip()
    name_in    = (request.form.get("name")       or "").strip()
    category   = (request.form.get("category")   or "").strip()
    subcategory= (request.form.get("subcategory") or "").strip()
    era        = (request.form.get("era")         or "").strip()
    notes      = (request.form.get("notes")       or "").strip()
    author     = (request.form.get("author")      or "").strip()
    license_   = (request.form.get("license")     or "").strip()
    gauge_str  = (request.form.get("gauge")       or "").strip()
    # The selector posts one value per country; store them the way tickets do
    countries  = ",".join(
        c for c in dict.fromkeys(
            v.strip().upper() for v in request.form.getlist("countries[]") if v.strip()
        )
    ) or None
    ppm_str    = (request.form.get("px_per_meter") or "").strip()
    image_type = (request.form.get("image_type")  or "sides").strip()

    if not label:
        return jsonify({"error": "label is required"}), 400
    if image_type not in _VALID_IMAGE_TYPES:
        return jsonify({"error": "invalid image_type"}), 400

    gauge = None
    if gauge_str:
        try:
            gauge = int(gauge_str)
        except ValueError:
            return jsonify({"error": "gauge must be an integer"}), 400

    px_per_meter = None
    if ppm_str:
        try:
            px_per_meter = float(ppm_str)
        except ValueError:
            return jsonify({"error": "px_per_meter must be a number"}), 400
        if px_per_meter <= 0:
            return jsonify({"error": "px_per_meter must be positive"}), 400

    base_fields = {
        "category":     category or None,
        "subcategory":  subcategory or None,
        "era":          era or None,
        "notes":        notes or None,
        "px_per_meter": px_per_meter,
        "author":       author or None,
        "license":      license_ or None,
        "gauge":        gauge,
        "countries":    countries,
    }

    # A strip holding several cars is cut into one wagon per car instead, each with
    # its own name, label and slice of the picture.
    try:
        cuts  = sorted({int(c) for c in json.loads(request.form.get("cuts") or "[]")})
        units = json.loads(request.form.get("units") or "[]")
    except (TypeError, ValueError):
        return jsonify({"error": "cuts and units must be JSON"}), 400
    if cuts:
        if not isinstance(units, list):
            return jsonify({"error": "units must be a list"}), 400
        return _create_split(base_fields, image_type, cuts, units)

    try:
        name = insert_wagon(label, name_in, base_fields, image_type,
                            _uploaded_sides(image_type))
    except FileExistsError as e:
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"name": name, "label": label}), 201


def insert_wagon(label: str, name_in: str, base_fields: dict, image_type: str,
                 sides: list[tuple[str, object]]) -> str:
    """Save the (suffix, file) views and insert one wagon; returns its name.
    Raises FileExistsError for a taken explicit name, ValueError for a bad file."""
    # PK / image base path: explicit if given, otherwise derived from the label.
    # An explicit name must be free — silently suffixing it would surprise the caller.
    with pg_session() as pg:
        if name_in:
            name = _sanitize_name(name_in)
            if pg.execute(
                "SELECT 1 FROM wagons WHERE name = :n", {"n": name}
            ).fetchone():
                raise FileExistsError(f'name "{name}" already exists')
        else:
            name = _unique_name(pg, _sanitize_name(label))

    image_path = f"{CUSTOM_FOLDER}/{name}"

    # Save uploaded files. All sides of one wagon share a single format; the last
    # detected extension wins for the row (defaulting to 'gif' if nothing was uploaded).
    errors = []
    image_ext = "gif"
    for suffix, f in sides:
        try:
            image_ext = _save_image(f, f"{image_path}{suffix}")
        except ValueError as e:
            errors.append(f"{_SIDE_LABEL.get(suffix, 'file')}: {e}")

    if errors:
        raise ValueError("; ".join(errors))

    with pg_session() as pg:
        pg.execute(
            """
            INSERT INTO wagons (category, subcategory, label, era, image, name,
                                notes, image_type, image_ext, px_per_meter, author, license,
                                gauge, countries)
            VALUES (:category, :subcategory, :label, :era, :image, :name,
                    :notes, :image_type, :image_ext, :px_per_meter, :author, :license,
                    :gauge, :countries)
            """,
            {
                **base_fields,
                "label":      label,
                "image":      image_path,
                "name":       name,
                "image_type": image_type,
                "image_ext":  image_ext,
            },
        )
    return name


@wagons_admin_blueprint.route("<string:wname>", methods=["DELETE"])
@admin_required("vehicles_admin")
def delete_wagon(wname: str):
    with pg_session() as pg:
        if not pg.execute("SELECT 1 FROM wagons WHERE name = :n", {"n": wname}).fetchone():
            return jsonify({"error": "not found"}), 404
        pg.execute("DELETE FROM wagons WHERE name = :n", {"n": wname})

    return "", 204
