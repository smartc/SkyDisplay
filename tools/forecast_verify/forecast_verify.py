#!/usr/bin/env python3
"""Forecast verification for SkyDisplay's GO / MAYBE / NO.

Keeps every new Clear Sky Chart (chart.gif from cds.darkdragonsastro.com) and the sky sensor's measured cloud
cover (from CloudRoll), then scores each cloud model, and SkyDisplay's blend, against what the sky actually did,
at the lead times you look at the forecast: the day before, the morning of and the afternoon of.

    forecast_verify.py collect            fetch the chart if it changed, pull new CloudRoll readings (run every 20 min)
                                          and, if set up, indi-allsky's star count and CloudDetect's P(cloudy)
    forecast_verify.py backfill [--days N] read the sky observations further back, once, after adding a source
    forecast_verify.py report [--days N]  accuracy per model and lead time, suggested weights
    forecast_verify.py nights [--days N]  night by night: what each lead time said, and what happened
    forecast_verify.py export FILE.csv    every forecast hour paired with its observation, for your own analysis
    forecast_verify.py updates [--days N] when new charts appeared, to line the lead times up with them

The chart decoding mirrors firmware/SkyDisplay/forecast.cpp; keep the two in step if the chart layout changes.
Needs Python 3.9+ and Pillow (CloudRoll's virtual environment has it).
"""

import argparse
import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = Path(__file__).resolve().parent
UA = "SkyDisplay-forecast-verify/1.0"
MODELS = ("rdps", "ecmwf", "hrrr")
MODEL_NAME = {"rdps": "RDPS", "ecmwf": "ECMWF", "hrrr": "HRRR", "blend": "Blend"}

DEFAULTS = {
    "chart": "",                                  # chart ID (e.g. abcde) or chart page URL
    "cloudroll_url": "http://127.0.0.1:8090",     # CloudRoll's web UI (its /api/ endpoints)
    # Optional extra sky observations; leave empty to skip. indi-allsky's star count catches thin high cloud that
    # the IR sensor reads as clear. The allsky host must be in the same time zone (its chart times are local).
    "allsky_url": "",                             # indi-allsky web UI, e.g. https://allsky.local/indi-allsky
    "allsky_camera_id": 1,
    "clouddetect_url": "",                        # CloudDetect's web UI, e.g. http://127.0.0.1:8091
    "timezone": "UTC",                            # IANA zone for "morning of", "afternoon of" and night dates
    "database": "forecast_verify.sqlite",         # relative to this script
    "min_samples_per_hour": 20,                   # sensor readings needed for an hour to count
    # The forecast in effect at each of these local times is the one scored for that night.
    # day: 0 = the night's own date (evening it starts), -1 = the day before.
    "leads": [
        {"name": "day before", "day": -1, "time": "18:00"},
        {"name": "morning of", "day": 0, "time": "06:00"},
        {"name": "evening of", "day": 0, "time": "18:00"},
    ],
    "max_forecast_age_hours": 8,                  # ignore a lead time if the newest chart then was older than this
    # What the sky did, for scoring: the cloudiest of the IR sensor's cloud %, the star count's shortfall from a
    # clear night, and CloudDetect's P(cloudy) as a %. The IR sensor misses thin high cloud; the other two don't.
    "observed": {
        "use_stars": True,
        "use_clouddetect": True,
        "star_ref_percentile": 90,     # a clear night's star count: this percentile of full-exposure hours ...
        "star_ref_days": 30,           # ... over this many days up to the night (moonlit hours pull it down)
        "star_min_exposure": 0.5,      # skip the star count when the exposure is below this share of the longest
    },
    # SkyDisplay's scoring settings (the Forecast tab); keep them the same as the display's.
    "scoring": {
        "good_max_cloud": 20, "good_min_trans": 3, "go_min_hours": 4, "lone_hours": 3,
        "weights": {"rdps": 5, "ecmwf": 5, "hrrr": 5},
    },
}
# Fixed in the firmware's config.h
FAIR_MAX_CLOUD, FAIR_MIN_TRANS, MAYBE_MIN_RUN, MAYBE_MIN_TOTAL = 40, 2, 2, 4


# ---------------------------------------------------------------------------------------------- config / db
def load_config(path):
    cfg = json.loads(json.dumps(DEFAULTS))
    if path.exists():
        user = json.loads(path.read_text())
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    if not cfg["chart"]:
        sys.exit(f"Set \"chart\" in {path} (copy config.example.json).")
    try:
        cfg["tz"] = ZoneInfo(cfg["timezone"])
    except ZoneInfoNotFoundError:  # Windows without the tzdata package: use this computer's zone
        cfg["tz"] = datetime.now().astimezone().tzinfo
        cfg["tz_fallback"] = True
        print(f"Time zone {cfg['timezone']} not found (pip install tzdata); using this computer's.", file=sys.stderr)
    return cfg


def open_db(cfg):
    p = Path(cfg["database"])
    db = sqlite3.connect(p if p.is_absolute() else HERE / p)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY, fetched_utc INTEGER NOT NULL, start_utc INTEGER NOT NULL,
            sha TEXT NOT NULL, lat REAL, lon REAL, UNIQUE (sha, start_utc));
        CREATE TABLE IF NOT EXISTS forecasts (
            snapshot_id INTEGER NOT NULL REFERENCES snapshots(id), valid_utc INTEGER NOT NULL,
            rdps INTEGER, ecmwf INTEGER, hrrr INTEGER, trans INTEGER, seeing INTEGER,
            wind INTEGER, hum INTEGER, dark_rgb INTEGER, night INTEGER,
            PRIMARY KEY (snapshot_id, valid_utc));
        CREATE TABLE IF NOT EXISTS observations (
            hour_utc INTEGER PRIMARY KEY, cloud REAL, samples INTEGER, raining REAL, sqm REAL);
        CREATE TABLE IF NOT EXISTS allsky (
            hour_utc INTEGER PRIMARY KEY, stars REAL, stars_min INTEGER, stars_max INTEGER, exposure REAL,
            samples INTEGER);
        CREATE TABLE IF NOT EXISTS clouddetect (
            hour_utc INTEGER PRIMARY KEY, p_cloudy REAL, cloudy_frac REAL, samples INTEGER);
    """)
    return db


def meta(db, key, value=None):
    if value is None:
        r = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


# ------------------------------------------------------------------------------------------ chart decoding
# Geometry and colour keys from forecast.cpp (measured from the Dark Dragons chart.gif).
ROW_Y = {"rdps": 82, "ecmwf": 98, "hrrr": 114, "trans": 130, "seeing": 146, "dark": 162, "wind": 226, "hum": 242}
GRID_X0, FIRST_CELL_X = 131, 134
CLOUD_KEY = [0xFAFAFA, 0xE9E9E9, 0xC1C1C1, 0xADEDED, 0x99D9D9, 0x76B6F6, 0x62A2E2, 0x4E8ECE, 0x2666A6, 0x135393, 0x003E7E]
FIVE_KEY = [0xF9F9F9, 0xC7C7C7, 0x95D5D5, 0x63A3E3, 0x2C6CAC, 0x003F7F]
HUM_KEY = [0x08035D, 0x0D4D8D, 0x3070B0, 0x4E8ECE, 0x71B1F1, 0x80C0C0, 0x09FEED, 0x55FAAD,
           0x94FE6A, 0xEAFB16, 0xFEC600, 0xFC8602, 0xFE3401, 0xEA0000, 0xB70000, 0xE10000]
TWILIGHT_GREEN = 0x90


def nearest(rgb, key):
    if rgb == 0:
        return None  # black = no data
    r, g, b = rgb >> 16, (rgb >> 8) & 255, rgb & 255
    return min(range(len(key)), key=lambda i: (r - (key[i] >> 16)) ** 2 + (g - ((key[i] >> 8) & 255)) ** 2 + (b - (key[i] & 255)) ** 2)


def decode_chart(gif_bytes):
    """Return a list of hourly dicts (column 0 first), or raise ValueError if the layout changed."""
    from PIL import Image  # only collect needs Pillow; the reports and the viewer don't
    im =Image.open(io.BytesIO(gif_bytes)).convert("RGB")
    w, h = im.size
    if w < 600 or h < 250:
        raise ValueError(f"unexpected size {w}x{h}")
    px = im.load()

    def at(row, x):
        r, g, b = px[x, ROW_Y[row]]
        return (r << 16) | (g << 8) | b

    starts = [x for x in range(GRID_X0, w) if at("rdps", x) != 0 and at("rdps", x - 1) == 0]
    if len(starts) < 48 or abs(starts[0] - FIRST_CELL_X) > 2:
        raise ValueError(f"chart layout changed (n={len(starts)}, x0={starts[0] if starts else -1})")
    for a, b in zip(starts, starts[1:]):
        if not 12 <= b - a <= 16:
            raise ValueError(f"chart layout changed (pitch {b - a})")
    cols = []
    for s in starts:
        x = s + 5
        cols.append({
            "rdps": nearest(at("rdps", x), CLOUD_KEY), "ecmwf": nearest(at("ecmwf", x), CLOUD_KEY),
            "hrrr": nearest(at("hrrr", x), CLOUD_KEY), "trans": nearest(at("trans", x), FIVE_KEY),
            "seeing": nearest(at("seeing", x), FIVE_KEY), "wind": nearest(at("wind", x), FIVE_KEY),
            "hum": nearest(at("hum", x), HUM_KEY), "dark_rgb": at("dark", x),
        })
    mark_nights(cols)
    return cols


def mark_nights(cols):
    """Same as markNights(): sun-down runs (red = 0) with the twilight cells trimmed off each end."""
    n, i = len(cols), 0
    red = lambda c: (c["dark_rgb"] >> 16) & 255
    green = lambda c: (c["dark_rgb"] >> 8) & 255
    while i < n:
        if red(cols[i]) != 0:
            cols[i]["night"] = False
            i += 1
            continue
        s = i
        while i < n and red(cols[i]) == 0:
            i += 1
        e = i - 1
        for k in range(s, e + 1):
            cols[k]["night"] = True
        if s > 0:
            k = s
            while k <= e and green(cols[k]) >= TWILIGHT_GREEN:
                cols[k]["night"] = False
                k += 1
        if i < n:
            k = e
            while k >= s and green(cols[k]) >= TWILIGHT_GREEN:
                cols[k]["night"] = False
                k -= 1


def chart_urls(chart):
    host, key = "cds.darkdragonsastro.com", chart.strip()
    m = re.match(r"https?://([^/]+)/.*?g/([^/.?]+)", key)
    if m:
        host, key = m.group(1), m.group(2)
    else:
        key = re.sub(r"^/?g/", "", key).split(".")[0].split("/")[0]
    key = key.lower()
    return f"https://{host}/g/{key}.html", f"https://{host}/g/{key}/chart.gif"


def http_get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers


def page_info(page_url):
    """UTC time of chart column 0 (the first map/cloud/<n>.html?valid= link) and the site's coordinates."""
    html = http_get(page_url)[0].decode("utf-8", "replace")
    m = re.search(r"map/cloud/\d+\.html\?valid=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)", html)
    if not m:
        raise ValueError("chart start time not found on the chart page")
    start = int(datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    c = re.search(r"maps\?q=(-?[\d.]+),(-?[\d.]+)", html)
    return start, (float(c.group(1)), float(c.group(2))) if c else (None, None)


# --------------------------------------------------------------------------------------------- collection
def collect_chart(cfg, db):
    page_url, gif_url = chart_urls(cfg["chart"])
    headers = {}
    etag = meta(db, "etag")
    if etag:
        headers["If-None-Match"] = etag
    try:
        gif, h = http_get(gif_url, headers)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            print("chart: unchanged")
            return
        raise
    sha = hashlib.sha256(gif).hexdigest()
    if db.execute("SELECT 1 FROM snapshots WHERE sha=?", (sha,)).fetchone():
        print("chart: unchanged (same image)")
        if h.get("ETag"):
            meta(db, "etag", h["ETag"])
        return
    cols = decode_chart(gif)
    start, (lat, lon) = page_info(page_url)
    now = int(time.time())
    cur = db.execute("INSERT OR IGNORE INTO snapshots (fetched_utc, start_utc, sha, lat, lon) VALUES (?,?,?,?,?)",
                     (now, start, sha, lat, lon))
    if cur.rowcount:
        sid = cur.lastrowid
        db.executemany("INSERT INTO forecasts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       [(sid, start + i * 3600, c["rdps"], c["ecmwf"], c["hrrr"], c["trans"], c["seeing"],
                         c["wind"], c["hum"], c["dark_rgb"], int(c["night"])) for i, c in enumerate(cols)])
        print(f"chart: new, {len(cols)} hours from {fmt_utc(start, cfg)}")
    if h.get("ETag"):
        meta(db, "etag", h["ETag"])


def collect_observations(cfg, db, days=3):
    """Hourly mean of the sensor's cloud cover over [hour - 30 min, hour + 30 min), matching the chart's
    hourly forecasts, from CloudRoll's per-day CSV. Re-reads the last few days so open days fill in."""
    base = cfg["cloudroll_url"].rstrip("/")
    info = json.loads(http_get(base + "/api/info")[0])
    buckets = {}
    for day in sorted(info.get("days", []))[-days:]:
        try:
            text = http_get(f"{base}/api/readings/{day}.csv", timeout=60)[0].decode()
        except urllib.error.HTTPError as e:
            print(f"cloudroll: {day}: HTTP {e.code}")
            continue
        for row in csv.DictReader(io.StringIO(text)):
            try:
                t = datetime.fromisoformat(row["time"]).timestamp()
                cloud = float(row["cloud_cover"])
            except (KeyError, ValueError):
                continue
            hour = int((t + 1800) // 3600 * 3600)
            b = buckets.setdefault(hour, [0, 0.0, 0.0, 0.0, 0])
            b[0] += 1
            b[1] += cloud
            b[2] += 1.0 if row.get("raining", "").lower() in ("true", "1") else 0.0
            if row.get("sqm"):
                try:
                    b[3] += float(row["sqm"])
                    b[4] += 1
                except ValueError:
                    pass
    rows = [(h, b[1] / b[0], b[0], b[2] / b[0], b[3] / b[4] if b[4] else None) for h, b in buckets.items()]
    db.executemany("INSERT OR REPLACE INTO observations VALUES (?,?,?,?,?)", rows)
    print(f"cloudroll: {len(rows)} hours updated")


def hour_of(t):
    """The chart hour a reading belongs to: [hour - 30 min, hour + 30 min)."""
    return int((t + 1800) // 3600 * 3600)


def median(xs):
    s = sorted(xs)
    n = len(s)
    return None if not n else s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def collect_allsky(cfg, db, since=None):
    """Hourly star count from indi-allsky's chart data (one value per image): median, min, max, and the median
    exposure (short exposures mean twilight or daylight, where the count means nothing). By default it re-reads
    from two hours before the last stored hour, so a stopped Pi catches up (up to 14 days)."""
    base = cfg.get("allsky_url", "").rstrip("/")
    if not base:
        return
    tz, now = cfg["tz"], int(time.time())
    if since is None:
        last = db.execute("SELECT MAX(hour_utc) FROM allsky").fetchone()[0]
        since = max(last - 2 * 3600, now - 14 * 86400) if last else now - 26 * 3600
    since = since // 3600 * 3600 - 1800  # start on an hour's boundary so the first hour is whole
    samples = {}
    for start in range(since, now, 12 * 3600):
        end = min(start + 12 * 3600, now)
        url = f"{base}/js/charts?camera_id={int(cfg.get('allsky_camera_id', 1))}&limit_s={end - start}&timestamp={end}"
        cd = json.loads(http_get(url, timeout=120)[0])["chart_data"]
        # Times are local HH:MM:SS with no date, oldest first: rebuild the dates from the window's start.
        prev = datetime.fromtimestamp(start, tz) - timedelta(minutes=1)
        for s, e in zip(cd.get("stars", []), cd.get("exp", [])):
            hh, mm, ss = map(int, s["x"].split(":"))
            t = prev.replace(hour=hh, minute=mm, second=ss, microsecond=0)
            while t < prev:
                t += timedelta(days=1)
            prev = t
            if s["y"] is not None:
                samples[int(t.timestamp())] = (s["y"], e["y"])
    buckets = {}
    for t, v in samples.items():
        buckets.setdefault(hour_of(t), []).append(v)
    rows = [(h, median([s for s, _ in v]), min(s for s, _ in v), max(s for s, _ in v), median([e for _, e in v]), len(v))
            for h, v in buckets.items() if h >= since + 1800]
    db.executemany("INSERT OR REPLACE INTO allsky VALUES (?,?,?,?,?,?)", rows)
    print(f"allsky: {len(rows)} hours updated")


def collect_clouddetect(cfg, db, hours=26):
    """Hourly mean P(cloudy) and share of readings judged cloudy, from CloudDetect's history (one a minute,
    night only). Its history goes back about two days."""
    base = cfg.get("clouddetect_url", "").rstrip("/")
    if not base:
        return
    now = int(time.time())
    buckets = {}
    for r in json.loads(http_get(f"{base}/api/history?hours={int(hours)}", timeout=60)[0]):
        if r.get("p") is None or r.get("src") not in (None, "fresh"):
            continue
        b = buckets.setdefault(hour_of(r["t"]), [0, 0.0, 0])
        b[0] += 1
        b[1] += r["p"]
        b[2] += r.get("state") == "cloudy"
    first = now - hours * 3600 + 1800  # the oldest hour may be cut short: keep it only if there's nothing better
    full = [(h, b[1] / b[0], b[2] / b[0], b[0]) for h, b in buckets.items() if h >= first]
    part = [(h, b[1] / b[0], b[2] / b[0], b[0]) for h, b in buckets.items() if h < first]
    db.executemany("INSERT OR REPLACE INTO clouddetect VALUES (?,?,?,?)", full)
    db.executemany("INSERT OR IGNORE INTO clouddetect VALUES (?,?,?,?)", part)
    print(f"clouddetect: {len(full) + len(part)} hours updated")


# ------------------------------------------------------------------------------------------------ scoring
def cloud_pct(v):
    return None if v is None else 100 - v * 10


def weights(cfg):
    w = {m: max(0, int(cfg["scoring"]["weights"].get(m, 0))) for m in MODELS}
    if not any(w.values()):
        w = dict.fromkeys(MODELS, 1)
    return w


def blend(hour, w):
    """Weighted mean cloud % of the models with data, as hourEval() does; None if none."""
    tot = sum(w[m] for m in MODELS if hour[m] is not None and w[m] > 0)
    if not tot:
        return None
    return 100 - 10 * sum(w[m] * hour[m] for m in MODELS if hour[m] is not None and w[m] > 0) / tot


def longest_run(flags):
    best = run = 0
    for f in flags:
        run = run + 1 if f else 0
        best = max(best, run)
    return best


def verdict_from(cloud_list, trans_list, sc):
    """GO / MAYBE / NO from hourly cloud % (and transparency, or None to ignore it), as rateNight() does."""
    good = [c is not None and c <= sc["good_max_cloud"] and (t is None or t >= sc["good_min_trans"])
            for c, t in zip(cloud_list, trans_list)]
    fair = [c is not None and c <= FAIR_MAX_CLOUD and (t is None or t >= FAIR_MIN_TRANS) and not g
            for c, t, g in zip(cloud_list, trans_list, good)]
    best = longest_run(good)
    if best >= sc["go_min_hours"]:
        return "GO"
    if best >= MAYBE_MIN_RUN or sum(good) + sum(fair) >= MAYBE_MIN_TOTAL:
        return "MAYBE"
    return "NO"


def display_verdict(hours, cfg):
    """What SkyDisplay (this version's rules and the configured weights) would have said for these night hours."""
    sc, w = cfg["scoring"], weights(cfg)
    v = verdict_from([blend(h, w) for h in hours], [max(0, h["trans"] or 0) for h in hours], sc)
    if v == "NO" and sc["lone_hours"] > 0:
        maxw = max(w.values())
        for m in MODELS:
            if w[m] <= 0:
                continue
            need = math.ceil(sc["lone_hours"] * maxw / w[m])
            clear = [h[m] is not None and cloud_pct(h[m]) <= sc["good_max_cloud"]
                     and (h["trans"] is None or h["trans"] <= 0 or h["trans"] >= sc["good_min_trans"]) for h in hours]
            if longest_run(clear) >= need:
                return "MAYBE"
    return v


# ------------------------------------------------------------------------------------------------ pairing
def night_of(ts, tz):
    """The night an hour belongs to: the local date of the evening it starts (00:00-11:59 counts as the night before)."""
    return (datetime.fromtimestamp(ts, tz) - timedelta(hours=12)).date()


def snapshot_for(db, cutoff_utc, max_age_h):
    r = db.execute("SELECT id, fetched_utc FROM snapshots WHERE fetched_utc <= ? ORDER BY fetched_utc DESC LIMIT 1",
                   (cutoff_utc,)).fetchone()
    return r[0] if r and cutoff_utc - r[1] <= max_age_h * 3600 else None


def lead_cutoff(night, lead, tz):
    hh, mm = map(int, lead["time"].split(":"))
    d = night + timedelta(days=lead["day"])
    return int(datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz).timestamp())


def scored(hours):
    """A night counts when most of its hours were observed."""
    return bool(hours) and sum(h["obs"] is not None for h in hours) >= 0.75 * len(hours)


def pairs(cfg, db, days, scored_only=True):
    """Yield (lead name, night date, [hour dicts with forecast + observed cloud]) for each scored night.
    With scored_only=False, also nights the sensor hasn't seen (yet), up to the last night forecast."""
    tz = cfg["tz"]
    seen = observed(cfg, db)
    obs = {h: o["obs"] for h, o in seen.items() if o.get("sensor") is not None}
    ends = [night_of(max(obs), tz)] if obs else []
    if not scored_only:
        r = db.execute("SELECT MAX(valid_utc) FROM forecasts").fetchone()
        if r and r[0]:
            ends.append(night_of(r[0], tz))
    if not ends:
        return
    last = max(ends)
    for k in range(days, -1, -1):
        night = last - timedelta(days=k)
        lo = int(datetime(night.year, night.month, night.day, 12, tzinfo=tz).timestamp())
        hi = lo + 24 * 3600
        for lead in cfg["leads"]:
            cut = lead_cutoff(night, lead, tz)
            sid = snapshot_for(db, cut, cfg["max_forecast_age_hours"])
            if sid is None:
                continue
            hours = [dict(zip(("valid", "rdps", "ecmwf", "hrrr", "trans"), r)) for r in db.execute(
                "SELECT valid_utc, rdps, ecmwf, hrrr, trans FROM forecasts WHERE snapshot_id=? AND night=1 "
                "AND valid_utc >= ? AND valid_utc < ? AND valid_utc > ? ORDER BY valid_utc", (sid, lo, hi, cut))]
            if not hours:
                continue
            for h in hours:
                h.update(dict.fromkeys(OBS_KEYS), **seen.get(h["valid"], {}))
            if not scored_only or scored(hours):
                yield lead["name"], night, hours


# ----------------------------------------------------------------------------------------------- commands
def fmt_utc(ts, cfg):
    return datetime.fromtimestamp(ts, cfg["tz"]).strftime("%a %d %b %H:%M")


def cmd_collect(cfg, db, args):
    ok = True
    for step in (collect_chart, collect_observations, collect_allsky, collect_clouddetect):
        try:
            step(cfg, db)
            db.commit()
        except Exception as e:  # one failing source shouldn't stop the other
            ok = False
            print(f"{step.__name__}: {e}", file=sys.stderr)
    return 0 if ok else 1


def cmd_backfill(cfg, db, args):
    """Read further back than collect does, as far as each source keeps (CloudRoll's days, indi-allsky's
    database, CloudDetect's ~2 days of history)."""
    ok = True
    for name, step in (("cloudroll", lambda: collect_observations(cfg, db, days=args.days)),
                       ("allsky", lambda: collect_allsky(cfg, db, since=int(time.time()) - args.days * 86400)),
                       ("clouddetect", lambda: collect_clouddetect(cfg, db, hours=args.days * 24))):
        try:
            step()
            db.commit()
        except Exception as e:
            ok = False
            print(f"{name}: {e}", file=sys.stderr)
    return 0 if ok else 1


SKY_KEYS = ("stars", "stars_max", "exposure", "cd_p", "cd_frac")


def sky_obs(db, lo=None, hi=None):
    """{hour_utc: {stars, stars_max, exposure, cd_p, cd_frac}} from indi-allsky and CloudDetect."""
    lo, hi = lo or 0, hi or 2 ** 62
    out = {}
    for h, s, mx, e in db.execute("SELECT hour_utc, stars, stars_max, exposure FROM allsky WHERE hour_utc >= ? AND hour_utc < ?", (lo, hi)):
        out.setdefault(h, {}).update(stars=s, stars_max=mx, exposure=e)
    for h, p, f in db.execute("SELECT hour_utc, p_cloudy, cloudy_frac FROM clouddetect WHERE hour_utc >= ? AND hour_utc < ?", (lo, hi)):
        out.setdefault(h, {}).update(cd_p=p, cd_frac=f)
    return out


OBS_KEYS = ("obs", "sensor", "star_cloud", "cd_cloud", "star_ref", "driver") + SKY_KEYS


def observed(cfg, db, lo=None, hi=None):
    """{hour_utc: {...}}: what the sky did each hour, as cloud %.
      sensor      the IR sensor's cloud % (CloudRoll), when it has enough readings
      star_cloud  100 * (1 - stars / star_ref): how far the hour's star count fell short of a clear night's
      cd_cloud    CloudDetect's mean P(cloudy), as a %
      obs         the cloudiest of those that are switched on and present; what the forecasts are scored against
      driver      which of them set obs
    star_ref is the star_ref_percentile of the hourly median star counts at full exposure over the star_ref_days
    up to the end of the hour's night, so it follows the camera and the season."""
    oc, tz = cfg.get("observed", DEFAULTS["observed"]), cfg["tz"]
    lo, hi = lo or 0, hi or 2 ** 62
    ref_days = int(oc.get("star_ref_days", 30))
    out = {}
    for h, c in db.execute("SELECT hour_utc, cloud FROM observations WHERE samples >= ? AND hour_utc >= ? AND hour_utc < ?",
                           (cfg["min_samples_per_hour"], lo, hi)):
        out[h] = {"sensor": c}
    sky = sky_obs(db, max(0, lo - (ref_days + 1) * 86400), hi)
    for h, s in sky.items():
        if lo <= h < hi:
            out.setdefault(h, {}).update(s)
    # Star reference: hours at (nearly) the longest exposure are the dark ones.
    max_exp = max((s.get("exposure") or 0 for s in sky.values()), default=0)
    full = sorted((h, s["stars"]) for h, s in sky.items()
                  if s.get("stars") and (s.get("exposure") or 0) >= 0.9 * max_exp > 0)
    refs = {}

    def star_ref(night):
        if night not in refs:
            end = int(datetime(night.year, night.month, night.day, 12, tzinfo=tz).timestamp()) + 86400
            xs = sorted(v for h, v in full if end - ref_days * 86400 <= h < end)
            pct_ = float(oc.get("star_ref_percentile", 90)) / 100
            refs[night] = xs[min(len(xs) - 1, int(pct_ * len(xs)))] if len(xs) >= 12 else None
        return refs[night]

    for h, o in out.items():
        o["star_cloud"] = o["cd_cloud"] = o["star_ref"] = None
        if oc.get("use_stars", True) and o.get("stars") is not None \
                and (o.get("exposure") or 0) >= float(oc.get("star_min_exposure", 0.5)) * max_exp > 0:
            ref = star_ref(night_of(h, tz))
            if ref:
                o["star_ref"] = ref
                o["star_cloud"] = max(0.0, min(100.0, 100 * (1 - o["stars"] / ref)))
        if oc.get("use_clouddetect", True) and o.get("cd_p") is not None:
            o["cd_cloud"] = 100 * o["cd_p"]
        parts = [(v, k) for k, v in (("sensor", o.get("sensor")), ("stars", o["star_cloud"]), ("clouddetect", o["cd_cloud"]))
                 if v is not None]
        o["obs"], o["driver"] = max(parts) if parts else (None, None)
    return out


def compute_report(cfg, db, days):
    """Accuracy per lead time and model, night verdict counts and suggested weights, as plain data."""
    sc, w = cfg["scoring"], weights(cfg)
    thr = sc["good_max_cloud"]
    keys = list(MODELS) + ["blend"]
    stats = {}    # (lead, model) -> sums
    nights = {}   # (lead, source) -> [(said, happened)]
    for lead, night, hours in pairs(cfg, db, days):
        seen = [h for h in hours if h["obs"] is not None]
        for m in keys:
            s = stats.setdefault((lead, m), {"n": 0, "abs": 0.0, "sq": 0.0, "bias": 0.0, "h": 0, "miss": 0, "fa": 0, "cn": 0})
            for h in seen:
                f = blend(h, w) if m == "blend" else cloud_pct(h[m])
                if f is None:
                    continue
                e = f - h["obs"]
                s["n"] += 1; s["abs"] += abs(e); s["sq"] += e * e; s["bias"] += e
                fc, oc = f <= thr, h["obs"] <= thr
                s["h" if fc and oc else "miss" if oc else "fa" if fc else "cn"] += 1
        happened = verdict_from([h["obs"] for h in hours], [None] * len(hours), sc)
        nights.setdefault((lead, "display"), []).append((display_verdict(hours, cfg), happened))
        for m in MODELS:  # each model on its own, as if it had all the weight
            v = verdict_from([cloud_pct(h[m]) for h in hours], [max(0, h["trans"] or 0) for h in hours], sc)
            nights.setdefault((lead, m), []).append((v, happened))

    lead_names = [l["name"] for l in cfg["leads"]]
    out = {"threshold": thr, "weights": w, "leads": lead_names, "hours": [], "nights": [], "suggested": {}}
    for lead in lead_names:
        for m in keys:
            s = stats.get((lead, m))
            if not s or not s["n"]:
                continue
            out["hours"].append({
                "lead": lead, "model": m, "n": s["n"], "mae": s["abs"] / s["n"], "bias": s["bias"] / s["n"],
                "hit": s["h"] / (s["h"] + s["miss"]) if s["h"] + s["miss"] else None,
                "false_clear": s["fa"] / (s["h"] + s["fa"]) if s["h"] + s["fa"] else None})
        for src in ["display"] + list(MODELS):
            r = nights.get((lead, src))
            if r:
                out["nights"].append({"lead": lead, "source": src, "n": len(r), "right": sum(a == b for a, b in r),
                                      "go_was_no": sum(a == "GO" and b == "NO" for a, b in r),
                                      "no_was_go": sum(a == "NO" and b == "GO" for a, b in r)})
        inv = {m: stats[(lead, m)]["n"] / stats[(lead, m)]["sq"] for m in MODELS
               if (lead, m) in stats and stats[(lead, m)]["n"] >= 30 and stats[(lead, m)]["sq"] > 0}
        if len(inv) >= 2:
            top = max(inv.values())
            out["suggested"][lead] = {m: round(10 * inv[m] / top) for m in MODELS if m in inv}
    return out


def cmd_report(cfg, db, args):
    r = compute_report(cfg, db, args.days)
    if not r["hours"]:
        print("Nothing to score yet: needs charts collected before a night and the sensor's readings for it.")
        return 0
    print(f"Hourly cloud, dark hours only. Clear = {r['threshold']}% or less. Observed = the cloudiest of the IR sensor, the"
          " star count's shortfall and CloudDetect. Bias = forecast minus observed: > 0 means the model forecast more cloud.\n")
    print(f"{'Lead time':<14}{'Model':<7}{'Hours':>6}{'MAE %':>7}{'Bias %':>8}{'Clear hit':>11}{'False clear':>13}")
    for lead in r["leads"]:
        rows = [x for x in r["hours"] if x["lead"] == lead]
        for x in rows:
            print(f"{lead:<14}{MODEL_NAME[x['model']]:<7}{x['n']:>6}{x['mae']:>7.0f}{x['bias']:>+8.0f}"
                  f"{pct(x['hit']):>11}{pct(x['false_clear']):>13}")
        if rows:
            print()
    print("Clear hit: of the hours observed clear, the share the model called clear."
          " False clear: of the hours the model called clear, the share that weren't.\n")

    print("Nights (the observed GO / MAYBE / NO uses cloud only; the forecasts include transparency):")
    print(f"{'Lead time':<14}{'Scored by':<10}{'Nights':>7}{'Right':>7}{'Said GO, was NO':>17}{'Said NO, was GO':>17}")
    for lead in r["leads"]:
        rows = [x for x in r["nights"] if x["lead"] == lead]
        for x in rows:
            name = "SkyDisplay" if x["source"] == "display" else MODEL_NAME[x["source"]]
            print(f"{lead:<14}{name:<10}{x['n']:>7}{x['right']:>7}{x['go_was_no']:>17}{x['no_was_go']:>17}")
        if rows:
            print()

    print("Suggested weights (1 / mean squared error, heaviest = 10), per lead time:")
    for lead in r["leads"]:
        s = r["suggested"].get(lead)
        print(f"  {lead}: " + (", ".join(f"{MODEL_NAME[m]} {v}" for m, v in s.items()) if s else "not enough hours yet (30 per model)"))
    print(f"\nCurrent weights: " + ", ".join(f"{MODEL_NAME[m]} {r['weights'][m]}" for m in MODELS))
    return 0


def pct(x):
    return "-" if x is None or x != x else f"{100 * x:.0f}%"


def night_rows(cfg, db, days, scored_only=True):
    """One dict per night: the sensor's verdict and clear hours, and per lead time SkyDisplay's verdict and each
    model's longest clear run. Newest first."""
    sc = cfg["scoring"]
    thr = sc["good_max_cloud"]
    rows = {}
    for lead, night, hours in pairs(cfg, db, days, scored_only):
        r = rows.setdefault(night, {"night": night.isoformat(), "leads": {}, "hours": hours})
        if len(hours) > len(r["hours"]) or (scored(hours) and not scored(r["hours"])):
            r["hours"] = hours  # the fullest view of the night's hours for the sensor columns
        r["leads"][lead] = {"verdict": display_verdict(hours, cfg),
                            "runs": {m: longest_run([h[m] is not None and cloud_pct(h[m]) <= thr for h in hours]) for m in MODELS}}
    out = []
    for night in sorted(rows, reverse=True):
        r = rows[night]
        hours = r.pop("hours")
        obs = [h["obs"] for h in hours]
        seen = sum(o is not None for o in obs)
        r["scored"] = seen >= 0.75 * len(obs) if obs else False
        r["sensor"] = verdict_from(obs, [None] * len(obs), sc) if r["scored"] else None
        r["clear_hours"] = sum(o is not None and o <= thr for o in obs)
        ir = [h["sensor"] for h in hours]  # the IR sensor on its own, as scored before the other sources
        r["ir_verdict"] = verdict_from(ir, [None] * len(ir), sc) if sum(x is not None for x in ir) >= 0.75 * len(ir) else None
        r["ir_clear_hours"] = sum(x is not None and x <= thr for x in ir)
        r["seen_hours"], r["dark_hours"] = seen, len(obs)
        stars = [h["stars"] for h in hours if h["stars"] is not None]
        cd = [h["cd_frac"] for h in hours if h["cd_frac"] is not None]
        r["stars"] = None if not stars else round(median(stars))     # median of the dark hours' medians
        r["stars_hours"] = len(stars)
        r["cd_cloudy"] = None if not cd else sum(cd) / len(cd)       # share of the dark hours' readings judged cloudy
        r["cd_hours"] = len(cd)
        out.append(r)
    return out


def cmd_nights(cfg, db, args):
    leads = [l["name"] for l in cfg["leads"]]
    print(f"{'Night':<12}{'Observed':<9}{'Clear h':>8}{'IR only':>9}{'Stars':>7}{'CD cloudy':>10}  " + "".join(f"{l:<26}" for l in leads))
    for r in reversed(night_rows(cfg, db, args.days)):
        cells = ""
        for l in leads:
            x = r["leads"].get(l)
            cells += f"{(x['verdict'] + '  ' + ' '.join(f'{MODEL_NAME[m][0]}{n}' for m, n in x['runs'].items())) if x else '-':<26}"
        stars = "-" if r["stars"] is None else r["stars"]
        print(f"{r['night']:<12}{r['sensor']:<9}{r['clear_hours']:>8}{r['ir_verdict'] or '-':>9}{stars:>7}{pct(r['cd_cloudy']):>10}  {cells}")
    print("\nStars: median star count over the dark hours (indi-allsky). CD cloudy: share of CloudDetect's readings judged cloudy.")
    print("Each lead time: SkyDisplay's verdict, then each model's longest clear run in hours (R RDPS, E ECMWF, H HRRR).")
    return 0


def cmd_export(cfg, db, args):
    w = weights(cfg)
    with open(args.file, "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["lead", "night", "valid_local", "rdps_pct", "ecmwf_pct", "hrrr_pct", "blend_pct", "transparency", "observed_pct", "observed_by", "ir_sensor_pct", "star_shortfall_pct",
                      "stars_median", "stars_max", "allsky_exposure_s", "clouddetect_p_cloudy", "clouddetect_cloudy_share"])
        for lead, night, hours in pairs(cfg, db, args.days):
            for h in hours:
                b = blend(h, w)
                out.writerow([lead, night.isoformat(), datetime.fromtimestamp(h["valid"], cfg["tz"]).strftime("%Y-%m-%d %H:%M"),
                              cloud_pct(h["rdps"]), cloud_pct(h["ecmwf"]), cloud_pct(h["hrrr"]),
                              None if b is None else round(b, 1), h["trans"], None if h["obs"] is None else round(h["obs"], 1), h["driver"],
                              None if h["sensor"] is None else round(h["sensor"], 1),
                              None if h["star_cloud"] is None else round(h["star_cloud"], 1),
                              h["stars"], h["stars_max"], h["exposure"],
                              None if h["cd_p"] is None else round(h["cd_p"], 3),
                              None if h["cd_frac"] is None else round(h["cd_frac"], 3)])
    print(f"wrote {args.file}")
    return 0


def cmd_updates(cfg, db, args):
    """When new charts appeared (first seen by collect), to line the lead times up with the chart's real updates."""
    since = int(time.time()) - args.days * 86400
    seen = [r[0] for r in db.execute("SELECT fetched_utc FROM snapshots WHERE fetched_utc >= ? ORDER BY fetched_utc", (since,))]
    if not seen:
        print("No charts collected in that time.")
        return 0
    tz = cfg["tz"]
    by_hour = {}
    for t in seen:
        h = datetime.fromtimestamp(t, tz).hour
        by_hour[h] = by_hour.get(h, 0) + 1
    days = max(1.0, (time.time() - seen[0]) / 86400)
    print(f"{len(seen)} new charts in {days:.1f} days ({len(seen) / days:.1f} a day). First seen, by local hour:")
    for h in range(24):
        n = by_hour.get(h, 0)
        print(f"  {h:02d}:00  {'#' * n}{'  ' + str(n) if n else ''}")
    print("\nLast 10:")
    for t in seen[-10:]:
        print("  " + fmt_utc(t, cfg))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-c", "--config", default=str(HERE / "config.json"), help="config file (default: config.json next to this script)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("collect", help="fetch a new chart and new sensor readings")
    p = sub.add_parser("backfill", help="read the sky observations further back (once, after adding a source)")
    p.add_argument("--days", type=int, default=14)
    for name in ("report", "nights", "updates"):
        p = sub.add_parser(name)
        p.add_argument("--days", type=int, default=60 if name == "report" else 14, help="days to look back")
    p = sub.add_parser("export")
    p.add_argument("file")
    p.add_argument("--days", type=int, default=365)
    args = ap.parse_args()
    cfg = load_config(Path(args.config))
    db = open_db(cfg)
    try:
        return {"collect": cmd_collect, "backfill": cmd_backfill, "report": cmd_report, "nights": cmd_nights, "export": cmd_export, "updates": cmd_updates}[args.cmd](cfg, db, args)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
