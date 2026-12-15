"""Speed calculator for a Frigate camera that watches a street from the side.

Frigate's own speed estimate struggles when the street is a thin strip far
away, so this reads each finished car event's recorded path from the Frigate
API and computes speed from left-right travel only:

    landmark A (x = x_a)  <-- len_ft feet along the curb -->  landmark B (x = x_b)

Speed = least-squares slope of x over time for the path points that fall
between the two landmarks, converted to mph.

Results:
  * /data/speeds.db    SQLite: every measured car and every skipped vehicle
  * /data/speeds.csv   one row per measured car
  * /data/latest.json  the last measured car
  * the Frigate event gets a sub label like "34 mph east medium"
  * GET /stats and GET /cars?hours=N on HTTP_PORT (for Home Assistant)

Standard library only. Camera-specific settings live in /data/settings.json
(no defaults - it waits until they are filled in); see the README.
"""
import csv
import json
import math
import os
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FRIGATE = os.environ.get("FRIGATE_URL", "http://frigate:5000").rstrip("/")
CAMERA = os.environ.get("CAMERA", "driveway")
def _envf(name):
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else None


# Camera-specific values. There are no defaults: every camera view is different.
# Set them in data/settings.json (see README, "Setup checklist").
X_A = _envf("X_A")          # landmark A: x position in the picture (0 = left edge, 1 = right edge)
X_B = _envf("X_B")          # landmark B: x position, to the right of A
LEN_FT = _envf("LEN_FT")    # real distance A -> B along the road, in feet
Y_MIN = _envf("Y_MIN")      # road band: where the BOTTOM of a car's box sits (0 = top, 1 = bottom)
Y_MAX = _envf("Y_MAX")
MARGIN = float(os.environ.get("X_MARGIN", "0.02"))
REQUIRED = ("x_a", "x_b", "len_ft", "y_min", "y_max", "speed_limit")
EXPLICIT = set()            # keys set in settings.json (derived values never overwrite them)
MIN_SPAN_FT = float(os.environ.get("MIN_SPAN_FT", "25"))
MIN_POINTS = int(os.environ.get("MIN_POINTS", "4"))
MAX_SECONDS = float(os.environ.get("MAX_SECONDS", "8"))
MIN_MPH, MAX_MPH = 5.0, 120.0
POLL = float(os.environ.get("POLL_SECONDS", "15"))
LOOKBACK = int(os.environ.get("LOOKBACK_SECONDS", "900"))
DATA = os.environ.get("DATA_DIR", "/data")
SET_SUB_LABEL = os.environ.get("SET_SUB_LABEL", "1") == "1"
SPEED_LIMIT = float(os.environ.get("SPEED_LIMIT", "30"))
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8090"))

FPS_TO_MPH = 3600 / 5280

# Tunable settings. Defaults below; /data/settings.json (re-read every poll)
# overrides them, so calibration can change without restarting the container.
S = {
    "x_a": X_A, "x_b": X_B, "len_ft": LEN_FT,   # REQUIRED: two landmarks and the distance between them
    "y_min": Y_MIN, "y_max": Y_MAX,             # REQUIRED: road band (bottom of the car boxes)
    # optional; null = worked out from the values above (see fill_derived)
    "accept_x_min": None, "accept_x_max": None,  # where along the picture points are used
    "moving_right_is_eastbound": True,          # False if cars moving right in the picture go west
    "min_points": MIN_POINTS, "min_span_ft": MIN_SPAN_FT,
    "three_point_min_span_ft": 40,             # 3 points are OK if they span this far
    "max_seconds": MAX_SECONDS,
    "eastbound_factor": 1.0,                    # per-lane corrections (far lane looks smaller)
    "westbound_factor": 1.0,                    # applied to both speed and length
    "eastbound_length_factor": 0.0,             # separate length (size) correction per lane;
    "westbound_length_factor": 0.0,             # 0 = use the speed factor above
    "speed_limit": SPEED_LIMIT,
    # size classes from the detection box length (feet, after lane correction)
    "size_small_max_ft": 15.0,                  # compact cars, motorcycles
    "size_medium_max_ft": 21.0,                 # sedans, SUVs, minivans
    "size_large_max_ft": 27.0,                  # pickups, full-size vans; above = very large
    # headlight glare makes the box wobble: steps shorter than this are ignored
    # when checking that the car moves one way
    "jitter_ft": 2.0,
    "forward_fraction": 0.75,                   # share of real steps that must go forward
    # night (local hours): looser rules, rows tagged night=1 so they can be filtered
    "night_start_hour": 17, "night_end_hour": 7,   # fallback only, if latitude/longitude are not set
    "latitude": 0.0, "longitude": 0.0,          # home location (settings.json only) for sunset/sunrise
    "night_sun_elevation": -3.0,                # night = sun lower than this (degrees; 0 = sunset)
    "night_y_min": None, "night_y_max": None,   # wider road band at night (headlight glare shifts boxes)
    "street_min_median_y": None, "street_max_median_y": None,   # path mostly outside = not a street car
    "night_forward_fraction": 0.6,
    "night_three_point_min_span_ft": 30,
    "max_fit_ft": 6.0,                        # reject paths this far from a straight line
    "three_point_min_seconds": 0.5,             # 3 points must cover at least this long
    "top10_since": 0.0,                         # Top 10 reset point (unix time); only cars after it count
}
TYPE_MODEL = os.environ.get("TYPE_MODEL", "vehicle_type")   # Frigate classification model name
STARTED = datetime.now().isoformat(timespec="seconds")
STATUS = {"recalc": None}

# also copy everything printed into /data/speed.log (readable from the share)
_print = print


def print(*args, **kwargs):  # noqa: A001
    _print(*args, **kwargs)
    try:
        with open(os.path.join(DATA, "speed.log"), "a") as f:
            f.write(datetime.now().strftime("%m-%d %H:%M:%S ") + " ".join(str(a) for a in args) + "\n")
    except Exception:
        pass
_settings_mtime = None


def load_settings():
    """Apply /data/settings.json if it changed. Unknown keys are ignored."""
    global _settings_mtime, SPEED_LIMIT
    path = os.path.join(DATA, "settings.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    if mtime == _settings_mtime:
        return False
    try:
        with open(path) as f:
            new = json.load(f)
        for k, v in new.items():
            if k not in S:
                continue
            if v is None:
                S[k] = None
                EXPLICIT.discard(k)
                continue
            if S[k] is None or isinstance(S[k], float):
                S[k] = float(v)
            else:
                S[k] = type(S[k])(v)
            EXPLICIT.add(k)
        SPEED_LIMIT = S["speed_limit"]
        _settings_mtime = mtime
        fill_derived()
        print(f"settings loaded: {json.dumps(S)}", flush=True)
        return True
    except Exception as e:
        print(f"settings.json not applied: {e}", flush=True)
        return False


def missing_required():
    """Camera-specific settings that are still empty."""
    return [k for k in REQUIRED if S.get(k) is None]


def fill_derived():
    """Work out the optional settings from the required ones, unless settings.json sets them."""
    if missing_required():
        return
    derived = {
        "accept_x_min": S["x_a"] - MARGIN, "accept_x_max": S["x_b"] + MARGIN,
        "night_y_min": S["y_min"] - 0.04, "night_y_max": S["y_max"] + 0.02,
        "street_min_median_y": S["y_min"] - 0.08, "street_max_median_y": S["y_max"] + 0.02,
    }
    for k, v in derived.items():
        if k not in EXPLICIT:
            S[k] = round(v, 3)


def sun_elevation(ts, lat, lon):
    """Approximate sun elevation in degrees (good to ~0.5 deg) for a unix time."""
    d = ts / 86400.0 - 10957.5                       # days since J2000.0
    g = math.radians((357.529 + 0.98560028 * d) % 360)
    q = (280.459 + 0.98564736 * d) % 360
    lam = math.radians(q + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.00000036 * d)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (18.697374558 + 24.06570982441908 * d) % 24
    ha = math.radians((gmst * 15 + lon) % 360) - ra
    la = math.radians(lat)
    return math.degrees(math.asin(math.sin(la) * math.sin(dec) + math.cos(la) * math.cos(dec) * math.cos(ha)))


def is_night_ts(ts):
    if S["latitude"] or S["longitude"]:
        return sun_elevation(ts, S["latitude"], S["longitude"]) < S["night_sun_elevation"]
    hr = datetime.fromtimestamp(ts).hour
    return hr >= S["night_start_hour"] or hr < S["night_end_hour"]


NOT_STREET = "not on street"


def ft_per_x():
    return S["len_ft"] / (S["x_b"] - S["x_a"])


def length_factor(direction):
    """Size correction for a lane: its own length factor if set, else the speed factor."""
    return S.get(f"{direction}_length_factor") or S[f"{direction}_factor"]


def vehicle_size(event, ft_per_unit_x):
    """Length from the best detection box width, and a rough size class."""
    label = event.get("label")
    box = (event.get("data") or {}).get("box") or []
    length = round(float(box[2]) * ft_per_unit_x, 1) if len(box) == 4 else None
    if label == "motorcycle":
        return length, "motorcycle"
    if label == "bus":
        return length, "bus"
    if length is None:
        return None, "unknown"
    if length <= S["size_small_max_ft"]:
        return length, "small"
    if length <= S["size_medium_max_ft"]:
        return length, "medium"
    if length <= S["size_large_max_ft"]:
        return length, "large"
    return length, "very large"


def find_type(event):
    """Vehicle type from Frigate's trained classification model, if it ran.
    Frigate stores object-classification attributes in the event data; the exact
    layout isn't documented, so look for the model name anywhere in it."""
    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == TYPE_MODEL and isinstance(v, str):
                    return v
                if isinstance(v, (dict, list)):
                    r = walk(v)
                    if r:
                        return r
                if isinstance(v, str) and v.startswith(TYPE_MODEL + ":"):
                    return v.split(":", 1)[1].strip()
        elif isinstance(o, list):
            for v in o:
                if isinstance(v, str) and v.startswith(TYPE_MODEL + ":"):
                    return v.split(":", 1)[1].strip()
                r = walk(v)
                if r:
                    return r
        return None
    t = walk(event)
    return None if t in (None, "none") else t
CSV_FIELDS = ["time", "mph", "direction", "event_id", "label", "points",
              "measured_ft", "seconds", "frigate_mph"]


def api(path, data=None):
    req = urllib.request.Request(FRIGATE + path)
    if data is not None:
        req.data = json.dumps(data).encode()
        req.add_header("Content-Type", "application/json")
        req.method = "POST"
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode() or "null")


def measure(event):
    """Return a result dict, or (None, reason) if the car can't be measured."""
    path = (event.get("data") or {}).get("path_data") or []
    fpx = ft_per_x()
    night = is_night_ts(float(event["start_time"]))
    ylo, yhi = (S["night_y_min"], S["night_y_max"]) if night else (S["y_min"], S["y_max"])
    all_y = sorted(float(y) for (x, y), t in path)
    if all_y:
        mid_y = all_y[len(all_y) // 2]
        if mid_y > S["street_max_median_y"] or mid_y < S["street_min_median_y"]:
            return None, f"not on the street (median y {mid_y:.2f})"
    pts = []
    for (x, y), t in path:
        if ylo <= y <= yhi and S["accept_x_min"] <= x <= S["accept_x_max"]:
            pts.append((float(t), float(x)))
    pts.sort()
    xs = [p[1] for p in pts]
    span_ft = (max(xs) - min(xs)) * fpx if xs else 0
    need = S["min_points"]
    three_span = S["night_three_point_min_span_ft"] if night else S["three_point_min_span_ft"]
    if len(pts) == 3 and span_ft >= three_span:
        need = 3
    if len(pts) < need:
        return None, f"only {len(pts)} points on the measured stretch"
    secs = pts[-1][0] - pts[0][0]
    if span_ft < S["min_span_ft"]:
        return None, f"travelled only {span_ft:.0f} ft in the zone"
    if secs <= 0 or secs > S["max_seconds"]:
        return None, f"took {secs:.1f} s (stopped or turning)"
    steps = [b[1] - a[1] for a, b in zip(pts, pts[1:])]
    main = 1 if sum(steps) > 0 else -1
    real = [s for s in steps if abs(s) * fpx >= S["jitter_ft"]]   # ignore small wobble
    frac = S["night_forward_fraction"] if night else S["forward_fraction"]
    if not real or sum(1 for s in real if s * main > 0) < frac * len(real):
        return None, "path goes back and forth"
    # least-squares slope of x over t
    n = len(pts)
    mt = sum(p[0] for p in pts) / n
    mx = sum(p[1] for p in pts) / n
    den = sum((p[0] - mt) ** 2 for p in pts)
    slope = sum((p[0] - mt) * (p[1] - mx) for p in pts) / den
    # how far the points stray from a steady-speed line (feet, RMS); a big value
    # means the tracker jumped between cars or the box wobbled badly
    fit_ft = (sum((p[1] - (mx + slope * (p[0] - mt))) ** 2 for p in pts) / n) ** 0.5 * fpx
    if fit_ft > S["max_fit_ft"]:
        return None, f"path is not a steady line ({fit_ft:.1f} ft off)"
    if n == 3 and secs < S["three_point_min_seconds"]:
        return None, f"only 3 points in {secs:.2f} s"
    raw = abs(slope) * fpx * FPS_TO_MPH
    # which way "moving right in the picture" is depends on the view: setting moving_right_is_eastbound
    direction = "eastbound" if (slope > 0) == bool(S["moving_right_is_eastbound"]) else "westbound"
    factor = S[f"{direction}_factor"]
    mph = raw * factor
    length_ft, size = vehicle_size(event, fpx * length_factor(direction))
    if not MIN_MPH <= mph <= MAX_MPH:
        return None, f"{mph:.0f} mph is outside {MIN_MPH:.0f}-{MAX_MPH:.0f}"
    return {
        "time": datetime.fromtimestamp(event["start_time"]).strftime("%Y-%m-%d %H:%M:%S"),
        "mph": round(mph, 1),
        "raw_mph": round(raw, 2),   # before lane correction, so data can be re-corrected later
        "direction": direction,
        "length_ft": length_ft,
        "size_class": size,
        "box_w": float(((event.get("data") or {}).get("box") or [0, 0, 0, 0])[2]),
        "vehicle_type": find_type(event),
        "event_id": event["id"],
        "label": event.get("label"),
        "points": n,
        "measured_ft": round(span_ft, 1),
        "seconds": round(secs, 2),
        "frigate_mph": round((event.get("data") or {}).get("average_estimated_speed") or 0, 1),
        "ts": float(event["start_time"]),
        "night": 1 if night else 0,
        "fit_ft": round(fit_ft, 2),
    }, None


# ---------------------------------------------------------------- database
DB_COLS = ["event_id", "ts", "time", "mph", "direction", "label", "points",
           "measured_ft", "seconds", "frigate_mph", "raw_mph", "length_ft",
           "size_class", "vehicle_type", "box_w", "night", "fit_ft"]


def db():
    con = sqlite3.connect(os.path.join(DATA, "speeds.db"), timeout=10)
    con.row_factory = sqlite3.Row
    return con


def db_init():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS cars (
            event_id TEXT PRIMARY KEY, ts REAL, time TEXT, mph REAL,
            direction TEXT, label TEXT, points INTEGER, measured_ft REAL,
            seconds REAL, frigate_mph REAL)""")
        con.execute("CREATE INDEX IF NOT EXISTS cars_ts ON cars(ts)")
        # one-time import of rows logged before the database existed
        if con.execute("SELECT COUNT(*) FROM cars").fetchone()[0] == 0:
            path = os.path.join(DATA, "speeds.csv")
            if os.path.exists(path):
                with open(path, newline="") as f:
                    for r in csv.DictReader(f):
                        ts = datetime.strptime(r["time"], "%Y-%m-%d %H:%M:%S").timestamp()
                        con.execute("INSERT OR IGNORE INTO cars (event_id, ts, time, mph, direction, label,"
                                    " points, measured_ft, seconds, frigate_mph) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    (r["event_id"], ts, r["time"], float(r["mph"]), r["direction"],
                                     r["label"], int(r["points"]), float(r["measured_ft"]),
                                     float(r["seconds"]), float(r["frigate_mph"] or 0)))
        # added later: speed before any lane correction (older rows: same as mph)
        cols = [r[1] for r in con.execute("PRAGMA table_info(cars)")]
        if "raw_mph" not in cols:
            con.execute("ALTER TABLE cars ADD COLUMN raw_mph REAL")
            con.execute("UPDATE cars SET raw_mph = mph")
        for col, typ in (("length_ft", "REAL"), ("size_class", "TEXT"), ("vehicle_type", "TEXT"),
                         ("box_w", "REAL"), ("night", "INTEGER"), ("fit_ft", "REAL")):
            if col not in cols:
                con.execute(f"ALTER TABLE cars ADD COLUMN {col} {typ}")
        # vehicles Frigate saw but the calculator could not measure, and why
        con.execute("""CREATE TABLE IF NOT EXISTS skipped (
            event_id TEXT PRIMARY KEY, ts REAL, reason TEXT)""")
        con.execute("CREATE INDEX IF NOT EXISTS skipped_ts ON skipped(ts)")
        # added 2026-12-12 for detection tuning: path points Frigate gave, event length, full reason
        scols = [r[1] for r in con.execute("PRAGMA table_info(skipped)")]
        for col, typ in (("points", "INTEGER"), ("event_secs", "REAL"), ("detail", "TEXT")):
            if col not in scols:
                con.execute(f"ALTER TABLE skipped ADD COLUMN {col} {typ}")


def reason_group(why):
    w = why.lower()
    for key, name in (("not on the street", NOT_STREET), ("points", "too few points"), ("back and forth", "jumpy path"),
                      ("stopped", "stopped or turning"), ("travelled", "too short"),
                      ("outside", "impossible speed"), ("steady line", "jumpy path"),
                      ("3 points in", "too few points")):
        if key in w:
            return name
    return "other"


def db_skip(ev, why):
    with db() as con:
        pts = len((ev.get("data") or {}).get("path_data") or [])
        dur = (float(ev["end_time"]) - float(ev["start_time"])) if ev.get("end_time") else None
        con.execute("INSERT OR IGNORE INTO skipped (event_id, ts, reason, points, event_secs, detail) "
                    "VALUES (?,?,?,?,?,?)",
                    (ev["id"], float(ev["start_time"]), reason_group(why), pts, dur, why))


def recalc_all():
    """Re-apply the current calibration to every stored car: lane-corrected mph,
    length and size class. Fills in box widths for older rows from Frigate
    (Frigate keeps events ~7+ days). Runs at startup and when settings change."""
    with db() as con:
        rows = con.execute("SELECT event_id, label, direction, raw_mph, box_w, vehicle_type "
                           "FROM cars").fetchall()
        fetched = 0
        for r in rows:
            box_w, vtype = r["box_w"], r["vehicle_type"]
            if box_w is None and fetched < 2000:
                try:
                    ev = api(f"/api/events/{r['event_id']}")
                    box = (ev.get("data") or {}).get("box") or []
                    box_w = float(box[2]) if len(box) == 4 else -1.0
                    vtype = vtype or find_type(ev)
                except Exception:
                    box_w = -1.0   # event gone from Frigate; don't ask again
                fetched += 1
            factor = S[f"{r['direction']}_factor"]
            fake = {"label": r["label"],
                    "data": {"box": [0, 0, box_w, 0]} if box_w and box_w > 0 else {}}
            length, size = vehicle_size(fake, ft_per_x() * length_factor(r["direction"]))
            con.execute("UPDATE cars SET mph=?, box_w=?, length_ft=?, size_class=?, vehicle_type=? "
                        "WHERE event_id=?",
                        (round(r["raw_mph"] * factor, 1), box_w, length, size, vtype, r["event_id"]))
    STATUS["recalc"] = f"{datetime.now().isoformat(timespec='seconds')}: {len(rows)} cars"
    print(f"recalculated {len(rows)} stored cars ({fetched} box sizes fetched from Frigate)", flush=True)


def db_add(res):
    with db() as con:
        con.execute(f"INSERT OR IGNORE INTO cars ({','.join(DB_COLS)}) VALUES "
                    f"({','.join('?' * len(DB_COLS))})", [res[c] for c in DB_COLS])


def p85(values):
    """85th percentile (the speed 85% of drivers stay under)."""
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * 0.85
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def median(values):
    if not values:
        return None
    v = sorted(values)
    n = len(v)
    return round(v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2, 1)


def pace(values):
    """The 10 mph band (whole-mph start) holding the most cars."""
    if not values:
        return None
    best = None
    for lo in range(int(min(values)), int(max(values)) + 1):
        n = sum(1 for m in values if lo <= m < lo + 10)
        if best is None or n > best[1]:
            best = (lo, n)
    return {"low": best[0], "high": best[0] + 10, "count": best[1],
            "pct": round(100 * best[1] / len(values))}


SPREAD_BINS = [(0, 25, "under 25"), (25, 30, "25-29"), (30, 35, "30-34"), (35, 40, "35-39"),
               (40, 45, "40-44"), (45, 50, "45-49"), (50, 999, "50+")]


def spread(values):
    """Cars per 5 mph band."""
    out = []
    for lo, hi, name in SPREAD_BINS:
        n = sum(1 for m in values if lo <= m < hi)
        out.append({"band": name, "count": n,
                    "pct": round(100 * n / len(values)) if values else 0})
    return out


def summary(rows):
    mph = [r["mph"] for r in rows]
    sizes = [r["size_class"] for r in rows if r["size_class"]]
    heavy = sum(1 for s in sizes if s in ("very large", "bus"))
    pickup = sum(1 for s in sizes if s == "large")
    return {
        "median_mph": median(mph),
        "pace": pace(mph),
        "spread": spread(mph),
        "heavy_pct": round(100 * heavy / len(sizes)) if sizes else None,
        "large_pct": round(100 * pickup / len(sizes)) if sizes else None,
        "east_avg_mph": (lambda e: round(sum(e) / len(e), 1) if e else None)(
            [r["mph"] for r in rows if r["direction"] == "eastbound"]),
        "west_avg_mph": (lambda w: round(sum(w) / len(w), 1) if w else None)(
            [r["mph"] for r in rows if r["direction"] == "westbound"]),
        "count": len(mph),
        "avg_mph": round(sum(mph) / len(mph), 1) if mph else None,
        "max_mph": max(mph) if mph else None,
        "p85_mph": p85(mph),
        "speeders": sum(1 for m in mph if m > SPEED_LIMIT),
        "over5": sum(1 for m in mph if m >= SPEED_LIMIT + 5),
        "over10": sum(1 for m in mph if m >= SPEED_LIMIT + 10),
        "pct_over": round(100 * sum(1 for m in mph if m > SPEED_LIMIT) / len(mph)) if mph else None,
        "pct_over5": round(100 * sum(1 for m in mph if m >= SPEED_LIMIT + 5) / len(mph)) if mph else None,
        "pct_over10": round(100 * sum(1 for m in mph if m >= SPEED_LIMIT + 10) / len(mph)) if mph else None,
        "eastbound": sum(1 for r in rows if r["direction"] == "eastbound"),
        "westbound": sum(1 for r in rows if r["direction"] == "westbound"),
        "by_size": group_by(rows, "size_class"),
        "by_type": group_by(rows, "vehicle_type"),
    }


def group_by(rows, key):
    """{class: {"count": n, "avg_mph": x}} for the given column (rows without it skipped)."""
    out = {}
    for r in rows:
        k = r[key]
        if not k:
            continue
        g = out.setdefault(k, {"count": 0, "sum": 0.0})
        g["count"] += 1
        g["sum"] += r["mph"]
    return {k: {"count": g["count"], "avg_mph": round(g["sum"] / g["count"], 1)}
            for k, g in sorted(out.items(), key=lambda kv: -kv[1]["count"])}


TRACKING_REASONS = ("too few points",)   # Frigate lost the car: a camera/lighting/tracking problem


def detection(con, since):
    """Day vs night: how many vehicles were seen, how many got a speed, and why the rest didn't."""
    out = {}
    for name in ("day", "night"):
        out[name] = {"seen": 0, "measured": 0, "pct": None, "reasons": {}, "points_measured": [],
                     "points_skipped": [], "lost_tracking": 0, "lost_zone": 0, "lost_rules": 0,
                     "skip_points": {"0-1": 0, "2": 0, "3": 0, "4+": 0}, "not_street": 0}
    for ts, pts in con.execute("SELECT ts, points FROM cars WHERE ts >= ?", (since,)):
        d = out["night" if is_night_ts(ts) else "day"]
        d["seen"] += 1
        d["measured"] += 1
        d["points_measured"].append(pts or 0)
    for ts, reason, pts in con.execute("SELECT ts, reason, points FROM skipped WHERE ts >= ?", (since,)):
        d = out["night" if is_night_ts(ts) else "day"]
        if reason == NOT_STREET:          # parked / driveway: not counted as traffic
            d["not_street"] += 1
            continue
        d["seen"] += 1
        d["reasons"][reason] = d["reasons"].get(reason, 0) + 1
        if reason in TRACKING_REASONS:
            # few points ON THE STRETCH: either Frigate barely tracked it (few points at all)
            # or it was tracked but mostly outside the measuring zone (zone/position problem)
            if pts is not None and pts >= S["min_points"]:
                d["lost_zone"] += 1
            else:
                d["lost_tracking"] += 1
        else:
            d["lost_rules"] += 1
        if pts is not None:
            d["points_skipped"].append(pts)
            d["skip_points"]["0-1" if pts <= 1 else "2" if pts == 2 else "3" if pts == 3 else "4+"] += 1
    for d in out.values():
        seen = d["seen"]
        d["pct"] = round(100 * d["measured"] / seen) if seen else None
        d["lost_tracking_pct"] = round(100 * d["lost_tracking"] / seen) if seen else None
        d["lost_rules_pct"] = round(100 * d["lost_rules"] / seen) if seen else None
        d["lost_zone_pct"] = round(100 * d["lost_zone"] / seen) if seen else None
        pm, ps = d.pop("points_measured"), d.pop("points_skipped")
        d["avg_points_measured"] = round(sum(pm) / len(pm), 1) if pm else None
        d["avg_points_skipped"] = round(sum(ps) / len(ps), 1) if ps else None
        d["reasons"] = dict(sorted(d["reasons"].items(), key=lambda kv: -kv[1]))
    return out


def detection_daily(con, days=7):
    """Per calendar day: day % and night % measured (night = before night_end_hour and after night_start_hour)."""
    start = (datetime.now() - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = []
    for i in range(days):
        a = start + timedelta(days=i)
        b = a + timedelta(days=1)
        r = {"date": a.strftime("%a %b %d").replace(" 0", " ")}
        for name in ("day", "night"):
            r[name + "_seen"] = 0
            r[name + "_measured"] = 0
        for table, measured, extra in (("cars", 1, ""), ("skipped", 0, f" AND reason != '{NOT_STREET}'")):
            for (ts,) in con.execute(f"SELECT ts FROM {table} WHERE ts >= ? AND ts < ?{extra}",
                                     (a.timestamp(), b.timestamp())):
                k = "night" if is_night_ts(ts) else "day"
                r[k + "_seen"] += 1
                r[k + "_measured"] += measured
        for name in ("day", "night"):
            s = r[name + "_seen"]
            r[name + "_pct"] = round(100 * r[name + "_measured"] / s) if s else None
        rows.append(r)
    return rows


def stats():
    now = time.time()
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with db() as con:
        last = con.execute("SELECT * FROM cars ORDER BY ts DESC LIMIT 1").fetchone()
        q = "SELECT mph, direction, size_class, vehicle_type FROM cars WHERE ts >= ?"
        today = con.execute(q, (midnight,)).fetchall()
        hour = con.execute(q, (now - 3600,)).fetchall()
        week = con.execute(q, (now - 7 * 86400,)).fetchall()
        month = con.execute(q, (now - 30 * 86400,)).fetchall()
        month_labels = {r[0] or "car": r[1] for r in con.execute(
            "SELECT label, COUNT(*) FROM cars WHERE ts >= ? GROUP BY label", (now - 30 * 86400,))}
        month_skipped = con.execute("SELECT COUNT(*) FROM skipped WHERE ts >= ? AND reason != ?",
                                    (now - 30 * 86400, NOT_STREET)).fetchone()[0]
        first_ts = con.execute("SELECT MIN(ts) FROM cars").fetchone()[0]
        total = con.execute("SELECT COUNT(*) FROM cars").fetchone()[0]
        fast = con.execute("SELECT ts, mph, direction, size_class, vehicle_type, points, fit_ft "
                           "FROM cars WHERE ts >= ? ORDER BY mph DESC LIMIT 1",
                           (now - 86400,)).fetchone()
        top10 = con.execute("SELECT ts, mph, direction, size_class, event_id FROM cars WHERE ts >= ? "
                            "ORDER BY mph DESC LIMIT 10",
                            (max(now - 7 * 86400, float(S["top10_since"])),)).fetchall()
        top5_6h = con.execute("SELECT ts, mph, direction, size_class, event_id FROM cars WHERE ts >= ? "
                              "ORDER BY mph DESC LIMIT 5", (now - 6 * 3600,)).fetchall()
        day_cars = con.execute("SELECT ts, direction, mph FROM cars WHERE ts >= ?",
                               (now - 86400,)).fetchall()
        day_skips = [r[0] for r in con.execute("SELECT ts FROM skipped WHERE ts >= ? AND reason != ?",
                                               (now - 86400, NOT_STREET))]
    # last 24 h by clock hour, oldest first, hours with any vehicle only
    hours = {}
    for r in day_cars:
        h = hours.setdefault(int(r["ts"] // 3600), {"east": 0, "west": 0, "counted": 0, "mph": []})
        h["east" if r["direction"] == "eastbound" else "west"] += 1
        h["counted"] += 1
        h["mph"].append(r["mph"])
    for ts in day_skips:
        hours.setdefault(int(ts // 3600), {"east": 0, "west": 0, "counted": 0, "mph": []})["counted"] += 1
    by_hour = [{"hour": datetime.fromtimestamp(k * 3600).strftime("%a %I %p").replace(" 0", " "),
                "counted": v["counted"], "east": v["east"], "west": v["west"],
                "measured": v["east"] + v["west"],
                "pct": round(100 * (v["east"] + v["west"]) / v["counted"]) if v["counted"] else None,
                "night": is_night_ts(k * 3600 + 1800),
                "avg_mph": round(sum(v["mph"]) / len(v["mph"]), 1) if v["mph"] else None}
               for k, v in sorted(hours.items())]
    with db() as con:
        reasons = {r[0]: r[1] for r in con.execute(
            "SELECT reason, COUNT(*) FROM skipped WHERE ts >= ? AND reason != ? GROUP BY reason "
            "ORDER BY COUNT(*) DESC", (midnight, NOT_STREET))}
        not_street_today = con.execute("SELECT COUNT(*) FROM skipped WHERE ts >= ? AND reason = ?",
                                       (midnight, NOT_STREET)).fetchone()[0]
        skip_hour = con.execute("SELECT COUNT(*) FROM skipped WHERE ts >= ? AND reason != ?",
                                (now - 3600, NOT_STREET)).fetchone()[0]
        last_seen = con.execute("SELECT MAX(ts) FROM (SELECT MAX(ts) ts FROM cars "
                                "UNION ALL SELECT MAX(ts) FROM skipped WHERE reason != ?)",
                                (NOT_STREET,)).fetchone()[0]
        det = {"today": detection(con, midnight), "last24": detection(con, now - 86400),
               "week": detection(con, now - 7 * 86400), "daily": detection_daily(con, 7),
               "night_hours": (f"sun more than {abs(S['night_sun_elevation']):g} degrees below the horizon"
                               if S["latitude"] or S["longitude"]
                               else f"{S['night_start_hour']}:00-{S['night_end_hour']}:00")}
    skipped_today = sum(reasons.values())
    seen_today = len(today) + skipped_today
    return {
        "seen": {   # skipped are only counted since 2026-12-11 evening
            "today": seen_today, "measured_today": len(today), "skipped_today": skipped_today,
            "not_street_today": not_street_today,
            "measured_pct_today": round(100 * len(today) / seen_today) if seen_today else None,
            "last_hour": len(hour) + skip_hour, "measured_last_hour": len(hour),
            "skip_reasons_today": reasons,
            "last_ts": last_seen,
            "last_time": datetime.fromtimestamp(last_seen).astimezone().isoformat(timespec="seconds")
                         if last_seen else None,
        },
        "last_check": STATUS.get("check"),
        "speed_limit": SPEED_LIMIT,
        "last": dict(last) if last else None,
        "today": summary(today),
        "last_hour": summary(hour),
        "week": summary(week),
        "month": summary(month),
        "seen_30d": {   # every street vehicle Frigate tracked (car, pickup, SUV, bus, motorcycle...)
            "total": len(month) + month_skipped, "measured": len(month), "skipped": month_skipped,
            "measured_by_label": month_labels,
            "since": datetime.fromtimestamp(max(first_ts or now, now - 30 * 86400)).strftime("%b %d"),
        },
        "fastest_24h": dict(fast, time=datetime.fromtimestamp(fast["ts"]).astimezone()
                            .isoformat(timespec="seconds"),
                            when=datetime.fromtimestamp(fast["ts"]).strftime("%a %I:%M %p").replace(" 0", " ")) if fast else None,
        "by_hour_24h": by_hour,
        "detection": det,
        "spread_today": spread([r["mph"] for r in today]),
        "spread_7d": spread([r["mph"] for r in week]),
        "top10_7d": [{"when": datetime.fromtimestamp(r["ts"]).strftime("%a %I:%M %p").replace(" 0", " "),
                      "mph": r["mph"], "direction": r["direction"], "size": r["size_class"],
                      "event_id": r["event_id"]}
                     for r in top10],
        "top5_6h": [{"when": datetime.fromtimestamp(r["ts"]).strftime("%a %I:%M %p").replace(" 0", " "),
                     "mph": r["mph"], "direction": r["direction"], "size": r["size_class"],
                     "event_id": r["event_id"]}
                    for r in top5_6h],
        "top10_reset": (datetime.fromtimestamp(float(S["top10_since"])).strftime("%a %b %d %I:%M %p")
                        if float(S["top10_since"]) > now - 7 * 86400 else None),
        "all_time_cars": total,
        "updated": datetime.now().isoformat(timespec="seconds"),
        "service": {"started": STARTED, "last_recalc": STATUS["recalc"]},
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            if self.path.startswith("/stats"):
                body = stats()
            elif self.path.startswith("/cars"):
                # /cars?hours=24  -> list of measured cars (newest first)
                hours = 24.0
                if "hours=" in self.path:
                    hours = float(self.path.split("hours=")[1].split("&")[0])
                with db() as con:
                    body = [dict(r) for r in con.execute(
                        "SELECT * FROM cars WHERE ts >= ? ORDER BY ts DESC",
                        (time.time() - hours * 3600,))]
            else:
                self.send_error(404)
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self.send_error(500, str(e))

    def log_message(self, *args):  # keep the container log quiet
        pass


def load_done():
    try:
        with open(os.path.join(DATA, "processed.txt")) as f:
            return set(f.read().split())
    except FileNotFoundError:
        return set()


def save_done(done):
    keep = sorted(done)[-5000:]
    with open(os.path.join(DATA, "processed.txt"), "w") as f:
        f.write("\n".join(keep))


def record(res):
    path = os.path.join(DATA, "speeds.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(res)
    db_add(res)
    with open(os.path.join(DATA, "latest.json"), "w") as f:
        json.dump(res, f, indent=2)
    if SET_SUB_LABEL:
        try:
            api(f"/api/events/{res['event_id']}/sub_label",
                {"subLabel": f"{res['mph']:.0f} mph {res['direction'][:4]} {res['size_class']}"})
        except Exception as e:  # not critical
            print(f"  (could not set sub label: {e})", flush=True)


def events_since(after):
    q = (f"/api/events?cameras={CAMERA}&labels=car,motorcycle,bus"
         f"&after={after}&limit=500&include_thumbnails=0")
    return api(q) or []


def run_once(after, done, dry=False, verbose=False):
    count = 0
    for ev in sorted(events_since(after), key=lambda e: e["start_time"]):
        if ev["id"] in done or ev.get("end_time") is None:
            continue
        res, why = measure(ev)
        if res:
            count += 1
            print(f"{res['time']}  {res['mph']:5.1f} mph  {res['direction']:9}  "
                  f"({res['measured_ft']:.0f} ft in {res['seconds']:.2f} s, "
                  f"{res['points']} pts, fit {res['fit_ft']} ft{', night' if res['night'] else ''}; {res['size_class']} ~{res['length_ft']} ft"
                  f"{'; ' + res['vehicle_type'] if res['vehicle_type'] else ''})", flush=True)
            if not dry:
                record(res)
        else:
            if verbose:
                print(f"  skip {ev['id']}: {why}")
            if not dry:
                db_skip(ev, why)
        done.add(ev["id"])
    return count


def main():
    os.makedirs(DATA, exist_ok=True)
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        hours = float(sys.argv[2]) if len(sys.argv) > 2 else 2
        load_settings()
        n = run_once(int(time.time() - hours * 3600), set(), dry=True,
                     verbose="-v" in sys.argv)
        print(f"{n} cars measured (dry run, nothing saved)")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "revalidate":
        load_settings()
        db_init()
        do_revalidate()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "recheck":
        load_settings()
        db_init()
        do_recheck()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "fillskips":
        # fill points / event length / full reason for skipped rows stored before 2026-12-12
        load_settings()
        db_init()
        with db() as con:
            ids = [r[0] for r in con.execute("SELECT event_id FROM skipped WHERE points IS NULL")]
        done = 0
        for eid in ids:
            try:
                ev = api(f"/api/events/{eid}")
            except Exception:
                continue
            res, why = measure(ev)
            pts = len((ev.get("data") or {}).get("path_data") or [])
            dur = (float(ev["end_time"]) - float(ev["start_time"])) if ev.get("end_time") else None
            with db() as con:
                con.execute("UPDATE skipped SET points=?, event_secs=?, detail=? WHERE event_id=?",
                            (pts, dur, why or "passes now", eid))
            done += 1
        print(f"fillskips: updated {done} of {len(ids)}")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "backfill":
        # re-check the last N hours with the current rules; adds cars not yet stored
        hours = float(sys.argv[2]) if len(sys.argv) > 2 else 2
        load_settings()
        db_init()
        with db() as con:
            have = {r[0] for r in con.execute("SELECT event_id FROM cars")}
            con.execute("DELETE FROM skipped WHERE ts >= ?", (time.time() - hours * 3600,))
        n = run_once(int(time.time() - hours * 3600), have)
        print(f"backfill: {n} more cars stored")
        return
    os.makedirs(DATA, exist_ok=True)
    load_settings()
    fill_derived()
    waited = 0
    while missing_required():
        # nothing is measured until the camera-specific settings are filled in
        if waited % 600 == 0:
            print(f"Waiting for settings: fill in {', '.join(missing_required())} in "
                  f"{os.path.join(DATA, 'settings.json')} (see README, 'Setup checklist'). "
                  f"Checking again every {POLL:g} s.", flush=True)
        time.sleep(POLL)
        waited += POLL
        load_settings()
    print(f"Speed calculator: camera {CAMERA}, landmark A x={S['x_a']} -> B x={S['x_b']} = {S['len_ft']} ft, "
          f"road band y {S['y_min']}-{S['y_max']}", flush=True)
    db_repair()
    db_init()
    server = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Stats at http://<server>:{HTTP_PORT}/stats  (speed limit {SPEED_LIMIT} mph)", flush=True)
    done = load_done()
    me = os.path.abspath(__file__)
    my_mtime = os.path.getmtime(me)
    try:
        recalc_all()
    except Exception as e:
        print(f"recalc failed: {e}", flush=True)
    request = os.path.join(DATA, "recheck.request")
    while True:
        try:
            if load_settings():
                recalc_all()
            # maintenance asked for from the PC by creating data/recheck.request; runs HERE so
            # only this process writes the database (writing it over SMB corrupted it 2026-12-12)
            if os.path.exists(request):
                os.remove(request)
                print("recheck.request found: re-running the rules on all stored vehicles", flush=True)
                do_recheck()
                do_revalidate()
            run_once(int(time.time() - LOOKBACK), done)
            save_done(done)
            STATUS["check"] = datetime.now().astimezone().isoformat(timespec="seconds")
        except Exception as e:
            print(f"error: {e}", flush=True)
        time.sleep(POLL)
        # self-update: if speed.py was changed on the share, restart into the new
        # version (only if it compiles), so code updates need no SSH/docker restart
        try:
            if os.path.getmtime(me) != my_mtime:
                my_mtime = os.path.getmtime(me)
                with open(me) as f:
                    compile(f.read(), me, "exec")
                print("speed.py changed - restarting into the new version", flush=True)
                save_done(done)
                server.server_close()
                os.execv(sys.executable, [sys.executable, "-u", me] + sys.argv[1:])
        except SyntaxError as e:
            print(f"new speed.py has an error, still running the old one: {e}", flush=True)
        except Exception as e:
            print(f"self-update check failed: {e}", flush=True)


def db_repair():
    """Rebuild indexes if the database reports damage (table rows are kept as they are)."""
    try:
        with db() as con:
            res = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
            if res != ["ok"]:
                print(f"database check: {res[:5]} - rebuilding indexes", flush=True)
                con.execute("REINDEX")
                after = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
                print(f"after REINDEX: {after[:5]}", flush=True)
            else:
                print("database check: ok", flush=True)
    except Exception as e:
        print(f"database repair failed: {e}", flush=True)


def do_revalidate():
    # re-run the CURRENT rules on every stored car; ones that fail move to `skipped`
    if True:
        with db() as con:
            rows = con.execute("SELECT event_id, ts FROM cars").fetchall()
        dropped, kept, gone = 0, 0, 0
        for r in rows:
            try:
                ev = api(f"/api/events/{r['event_id']}")
            except Exception:
                gone += 1   # event no longer in Frigate: keep the row as it is
                continue
            res, why = measure(ev)
            with db() as con:
                if res:
                    kept += 1
                    con.execute("UPDATE cars SET night=?, fit_ft=?, mph=?, raw_mph=?, direction=?, "
                                "points=?, measured_ft=?, seconds=? WHERE event_id=?",
                                (res["night"], res["fit_ft"], res["mph"], res["raw_mph"],
                                 res["direction"], res["points"], res["measured_ft"],
                                 res["seconds"], r["event_id"]))
                else:
                    dropped += 1
                    con.execute("DELETE FROM cars WHERE event_id=?", (r["event_id"],))
                    con.execute("INSERT OR REPLACE INTO skipped (event_id, ts, reason, points, detail) "
                                "VALUES (?,?,?,?,?)",
                                (r["event_id"], r["ts"], reason_group(why),
                                 len((ev.get("data") or {}).get("path_data") or []), why))
                    print(f"  dropped {r['event_id']}: {why}")
        print(f"revalidate: kept {kept}, dropped {dropped}, not in Frigate {gone}", flush=True)


def do_recheck():
    # re-run the CURRENT rules on every skipped vehicle; ones that pass now become cars
    if True:
        with db() as con:
            rows = con.execute("SELECT event_id FROM skipped").fetchall()
        rescued, regrouped, gone = 0, {}, 0
        for (eid,) in rows:
            try:
                ev = api(f"/api/events/{eid}")
            except Exception:
                gone += 1
                continue
            res, why = measure(ev)
            if res:
                db_add(res)
                with db() as con:
                    con.execute("DELETE FROM skipped WHERE event_id=?", (eid,))
                rescued += 1
            else:
                g = reason_group(why)
                regrouped[g] = regrouped.get(g, 0) + 1
                with db() as con:
                    con.execute("UPDATE skipped SET reason=?, detail=? WHERE event_id=?", (g, why, eid))
        print(f"recheck: {rescued} now get a speed, still skipped {regrouped}, not in Frigate {gone}", flush=True)


if __name__ == "__main__":
    main()
