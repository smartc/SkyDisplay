#!/usr/bin/env python3
"""Forecast verification for SkyDisplay's GO / MAYBE / NO.

Keeps every new Clear Sky Chart (chart.gif from cds.darkdragonsastro.com) and the sky sensor's measured cloud
cover (from CloudRoll), then scores each cloud model, and SkyDisplay's blend, against what the sky actually did,
at the lead times you look at the forecast: the day before, the morning of and the afternoon of.

    forecast_verify.py collect            fetch the chart if it changed, pull new CloudRoll readings (run every 20 min)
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
from zoneinfo import ZoneInfo

from PIL import Image

HERE = Path(__file__).resolve().parent
UA = "SkyDisplay-forecast-verify/1.0"
MODELS = ("rdps", "ecmwf", "hrrr")
MODEL_NAME = {"rdps": "RDPS", "ecmwf": "ECMWF", "hrrr": "HRRR", "blend": "Blend"}

DEFAULTS = {
    "chart": "",                                  # chart ID (e.g. abcde) or chart page URL
    "cloudroll_url": "http://127.0.0.1:8090",     # CloudRoll's web UI (its /api/ endpoints)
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
    cfg["tz"] = ZoneInfo(cfg["timezone"])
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
    im = Image.open(io.BytesIO(gif_bytes)).convert("RGB")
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


def pairs(cfg, db, days):
    """Yield (lead name, night date, [hour dicts with forecast + observed cloud]) for each scored night."""
    tz = cfg["tz"]
    obs = {r[0]: r[1] for r in db.execute("SELECT hour_utc, cloud FROM observations WHERE samples >= ?",
                                          (cfg["min_samples_per_hour"],))}
    if not obs:
        return
    last = night_of(max(obs), tz)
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
                h["obs"] = obs.get(h["valid"])
            # Score only a night the sensor saw (most of it).
            if sum(h["obs"] is not None for h in hours) >= 0.75 * len(hours):
                yield lead["name"], night, hours


# ----------------------------------------------------------------------------------------------- commands
def fmt_utc(ts, cfg):
    return datetime.fromtimestamp(ts, cfg["tz"]).strftime("%a %d %b %H:%M")


def cmd_collect(cfg, db, args):
    ok = True
    for step in (collect_chart, collect_observations):
        try:
            step(cfg, db)
            db.commit()
        except Exception as e:  # one failing source shouldn't stop the other
            ok = False
            print(f"{step.__name__}: {e}", file=sys.stderr)
    return 0 if ok else 1


def cmd_report(cfg, db, args):
    sc, w = cfg["scoring"], weights(cfg)
    thr = sc["good_max_cloud"]
    keys = list(MODELS) + ["blend"]
    stats = {}    # (lead, model) -> dict
    nights = {}   # (lead, source) -> [said, happened]
    for lead, night, hours in pairs(cfg, db, args.days):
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
        said = display_verdict(hours, cfg)
        nights.setdefault((lead, "display"), []).append((said, happened))
        for m in MODELS:  # each model on its own, as if it had all the weight
            v = verdict_from([cloud_pct(h[m]) for h in hours], [max(0, h["trans"] or 0) for h in hours], sc)
            nights.setdefault((lead, m), []).append((v, happened))

    if not stats:
        print("Nothing to score yet: needs charts collected before a night and the sensor's readings for it.")
        return 0
    print(f"Hourly cloud, dark hours only. Clear = {thr}% or less. Forecast minus sensor: bias > 0 means the model"
          " forecast more cloud than the sensor saw.\n")
    print(f"{'Lead time':<14}{'Model':<7}{'Hours':>6}{'MAE %':>7}{'Bias %':>8}{'Clear hit':>11}{'False clear':>13}")
    for lead in [l["name"] for l in cfg["leads"]]:
        if not any(stats.get((lead, m), {}).get("n") for m in keys):
            continue
        for m in keys:
            s = stats.get((lead, m))
            if not s or not s["n"]:
                continue
            pod = s["h"] / (s["h"] + s["miss"]) if s["h"] + s["miss"] else float("nan")
            far = s["fa"] / (s["h"] + s["fa"]) if s["h"] + s["fa"] else float("nan")
            print(f"{lead:<14}{MODEL_NAME[m]:<7}{s['n']:>6}{s['abs'] / s['n']:>7.0f}{s['bias'] / s['n']:>+8.0f}"
                  f"{pct(pod):>11}{pct(far):>13}")
        print()
    print("Clear hit: of the hours the sensor saw clear, the share the model called clear."
          " False clear: of the hours the model called clear, the share that weren't.\n")

    print("Nights (the sensor's GO / MAYBE / NO uses cloud only; the forecasts include transparency):")
    print(f"{'Lead time':<14}{'Scored by':<10}{'Nights':>7}{'Right':>7}{'Said GO, was NO':>17}{'Said NO, was GO':>17}")
    for lead in [l["name"] for l in cfg["leads"]]:
        if (lead, "display") not in nights:
            continue
        for src in ["display"] + list(MODELS):
            r = nights.get((lead, src))
            if not r:
                continue
            right = sum(a == b for a, b in r)
            print(f"{lead:<14}{('SkyDisplay' if src == 'display' else MODEL_NAME[src]):<10}{len(r):>7}"
                  f"{right:>7}{sum(a == 'GO' and b == 'NO' for a, b in r):>17}{sum(a == 'NO' and b == 'GO' for a, b in r):>17}")
        print()

    print("Suggested weights (1 / mean squared error, heaviest = 10), per lead time:")
    for lead in [l["name"] for l in cfg["leads"]]:
        inv = {m: stats[(lead, m)]["n"] / stats[(lead, m)]["sq"] for m in MODELS
               if (lead, m) in stats and stats[(lead, m)]["n"] >= 30 and stats[(lead, m)]["sq"] > 0}
        if len(inv) < 2:
            print(f"  {lead}: not enough hours yet (30 per model)")
            continue
        top = max(inv.values())
        print(f"  {lead}: " + ", ".join(f"{MODEL_NAME[m]} {round(10 * inv[m] / top)}" for m in MODELS if m in inv))
    print(f"\nCurrent weights: " + ", ".join(f"{MODEL_NAME[m]} {w[m]}" for m in MODELS))
    return 0


def pct(x):
    return "-" if x != x else f"{100 * x:.0f}%"


def cmd_nights(cfg, db, args):
    sc, w = cfg["scoring"], weights(cfg)
    rows = {}
    for lead, night, hours in pairs(cfg, db, args.days):
        r = rows.setdefault(night, {"hours": hours})
        r[lead] = display_verdict(hours, cfg)
        r[lead + " runs"] = " ".join(f"{MODEL_NAME[m][0]}{longest_run([h[m] is not None and cloud_pct(h[m]) <= sc['good_max_cloud'] for h in hours])}"
                                     for m in MODELS)
    leads = [l["name"] for l in cfg["leads"]]
    print(f"{'Night':<12}{'Sensor':<8}{'Clear h':>8}  " + "".join(f"{l:<26}" for l in leads))
    for night in sorted(rows):
        r = rows[night]
        hours = r["hours"]
        obs = [h["obs"] for h in hours]
        happened = verdict_from(obs, [None] * len(obs), sc)
        clear = sum(o is not None and o <= sc["good_max_cloud"] for o in obs)
        cells = "".join(f"{(r.get(l, '-') + ('  ' + r[l + ' runs'] if l in r else '')):<26}" for l in leads)
        print(f"{night.isoformat():<12}{happened:<8}{clear:>8}  {cells}")
    print("\nEach lead time: SkyDisplay's verdict, then each model's longest clear run in hours (R RDPS, E ECMWF, H HRRR).")
    return 0


def cmd_export(cfg, db, args):
    w = weights(cfg)
    with open(args.file, "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["lead", "night", "valid_local", "rdps_pct", "ecmwf_pct", "hrrr_pct", "blend_pct", "transparency", "sensor_pct"])
        for lead, night, hours in pairs(cfg, db, args.days):
            for h in hours:
                b = blend(h, w)
                out.writerow([lead, night.isoformat(), datetime.fromtimestamp(h["valid"], cfg["tz"]).strftime("%Y-%m-%d %H:%M"),
                              cloud_pct(h["rdps"]), cloud_pct(h["ecmwf"]), cloud_pct(h["hrrr"]),
                              None if b is None else round(b, 1), h["trans"], None if h["obs"] is None else round(h["obs"], 1)])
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
        return {"collect": cmd_collect, "report": cmd_report, "nights": cmd_nights, "export": cmd_export, "updates": cmd_updates}[args.cmd](cfg, db, args)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
