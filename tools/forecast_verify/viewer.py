#!/usr/bin/env python3
"""Browse forecast_verify's results in a local web page.

    python viewer.py orangesky.iot.thesmarts.ca:projects/forecast_verify    over SSH (your ssh keys / config)
    python viewer.py \\\\server\\share\\forecast_verify                       a folder: local, mapped drive, sshfs mount
    python viewer.py ... --port 8765 --no-browser

It copies a consistent snapshot of the database (SQLite's backup, run on the remote machine for SSH) into a local
cache, then serves the page at http://127.0.0.1:<port>/. Refresh on the page takes a new snapshot. Only the
standard library is needed (and the tzdata package on Windows for the time zone; without it, this computer's
zone is used). Nothing on the remote machine is changed.
"""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forecast_verify as fv  # noqa: E402

CACHE = Path(tempfile.gettempdir()) / "forecast_verify_viewer"

# Runs on the remote machine (stdin to "python3 -"): consistent copy of the database to stdout.
REMOTE_BACKUP = r"""
import json, os, sqlite3, sys, tempfile
d = sys.argv[1]
cfg = json.load(open(os.path.join(d, "config.json")))
db = cfg.get("database", "forecast_verify.sqlite")
db = db if os.path.isabs(db) else os.path.join(d, db)
fd, t = tempfile.mkstemp(suffix=".sqlite"); os.close(fd)
s = sqlite3.connect(db); o = sqlite3.connect(t); s.backup(o); o.close(); s.close()
with open(t, "rb") as f: sys.stdout.buffer.write(f.read())
os.remove(t)
"""


def is_ssh(src):
    return ":" in src and not re.match(r"^[A-Za-z]:[\\/]", src) and not src.startswith("\\\\")


class Source:
    """Where the data lives, and the local snapshot of it."""

    def __init__(self, src):
        self.src = src
        self.lock = threading.Lock()
        self.taken = None
        self.error = None
        CACHE.mkdir(exist_ok=True)
        tag = re.sub(r"[^A-Za-z0-9]+", "_", src).strip("_")[-60:]
        self.db_path, self.cfg_path = CACHE / f"{tag}.sqlite", CACHE / f"{tag}.json"

    def refresh(self):
        with self.lock:
            try:
                if is_ssh(self.src):
                    host, path = self.src.split(":", 1)
                    path = path or "."
                    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host]
                    cfg = subprocess.run(ssh + [f"cat '{path}/config.json'"], capture_output=True, timeout=60)
                    if cfg.returncode:
                        raise RuntimeError(cfg.stderr.decode(errors="replace").strip() or "ssh failed")
                    data = subprocess.run(ssh + ["python3", "-", path], input=REMOTE_BACKUP.encode(),
                                          capture_output=True, timeout=300)
                    if data.returncode or not data.stdout.startswith(b"SQLite format 3"):
                        raise RuntimeError(data.stderr.decode(errors="replace").strip() or "no database came back")
                    tmp = self.db_path.with_suffix(".part")
                    tmp.write_bytes(data.stdout)
                    tmp.replace(self.db_path)
                    self.cfg_path.write_bytes(cfg.stdout)
                else:
                    d = Path(self.src)
                    cfg = json.loads((d / "config.json").read_text())
                    p = Path(cfg.get("database", "forecast_verify.sqlite"))
                    s = sqlite3.connect(f"file:{p if p.is_absolute() else d / p}?mode=ro", uri=True)
                    o = sqlite3.connect(self.db_path)
                    s.backup(o)
                    o.close(); s.close()
                    self.cfg_path.write_text(json.dumps(cfg))
                self.taken, self.error = time.time(), None
            except Exception as e:  # keep serving the last snapshot
                self.error = str(e)
        return self.error

    def open(self):
        cfg = fv.load_config(self.cfg_path)
        cfg["database"] = str(self.db_path)
        return cfg, fv.open_db(cfg)


# ------------------------------------------------------------------------------------------------- data
def summary(src, days):
    cfg, db = src.open()
    try:
        rep = fv.compute_report(cfg, db, days)
        nights = fv.night_rows(cfg, db, days, scored_only=False)
        tz = cfg["tz"]
        # Nights only the newest chart covers so far (tonight, tomorrow): listed so their forecast can be opened.
        listed = {n["night"] for n in nights}
        # The newest chart's verdict for each night it covers (dark hours from when it was seen on).
        latest = db.execute("SELECT id, fetched_utc FROM snapshots ORDER BY fetched_utc DESC LIMIT 1").fetchone()
        if latest:
            per_night = {}
            for v, r, e, h, t in db.execute("SELECT valid_utc, rdps, ecmwf, hrrr, trans FROM forecasts WHERE snapshot_id=? "
                                            "AND night=1 AND valid_utc > ? ORDER BY valid_utc", latest):
                per_night.setdefault(fv.night_of(v, tz).isoformat(), []).append(
                    {"valid": v, "rdps": r, "ecmwf": e, "hrrr": h, "trans": t, "obs": None})
            for n, hours in per_night.items():
                if n not in listed:
                    listed.add(n)
                    nights.append({"night": n, "leads": {}, "scored": False, "sensor": None, "clear_hours": 0,
                                   "seen_hours": 0, "dark_hours": 0, "stars": None, "cd_cloudy": None})
            for row in nights:
                hours = per_night.get(row["night"])
                row["newest"] = fv.display_verdict(hours, cfg) if hours else None
            nights.sort(key=lambda n: n["night"], reverse=True)
        fmt = lambda t: datetime.fromtimestamp(t, tz).strftime("%a %d %b %H:%M")
        seen = [r[0] for r in db.execute("SELECT fetched_utc FROM snapshots ORDER BY fetched_utc")]
        recent = [r for r in db.execute("SELECT fetched_utc, start_utc FROM snapshots ORDER BY fetched_utc DESC LIMIT 30")]
        obs = db.execute("SELECT COUNT(*), MIN(hour_utc), MAX(hour_utc) FROM observations").fetchone()
        extra = {}
        for table, key in (("allsky", "allsky_url"), ("clouddetect", "clouddetect_url")):
            n, a, b = db.execute(f"SELECT COUNT(*), MIN(hour_utc), MAX(hour_utc) FROM {table}").fetchone()
            extra[table] = {"on": bool(cfg.get(key)), "hours": n, "first": fmt(a) if a else None, "last": fmt(b) if b else None}
        since = time.time() - days * 86400
        by_hour = [0] * 24
        for t in seen:
            if t >= since:
                by_hour[datetime.fromtimestamp(t, tz).hour] += 1
        return {
            "source": src.src, "snapshot": fmt(src.taken) if src.taken else None, "error": src.error,
            "timezone": cfg["timezone"] if not cfg.get("tz_fallback") else
                        f"this computer's ({datetime.now(tz).strftime('%z')}; pip install tzdata for {cfg['timezone']})",
            "scoring": cfg["scoring"], "report": rep, "nights": nights,
            "leads": [dict(l) for l in cfg["leads"]],
            "charts": {"total": len(seen), "first": fmt(seen[0]) if seen else None, "by_hour": by_hour,
                       "recent": [{"seen": fmt(a), "starts": fmt(b)} for a, b in recent]},
            "observations": {"hours": obs[0], "first": fmt(obs[1]) if obs[1] else None, "last": fmt(obs[2]) if obs[2] else None},
            **extra,
        }
    finally:
        db.close()


def night_detail(src, night_iso):
    """Every lead time's forecast for one night, plus the newest chart, with the sensor's hourly cloud."""
    cfg, db = src.open()
    try:
        tz, w = cfg["tz"], fv.weights(cfg)
        night = date.fromisoformat(night_iso)
        lo = int(datetime(night.year, night.month, night.day, 12, tzinfo=tz).timestamp())
        hi = lo + 86400
        seen = fv.observed(cfg, db, lo, hi)
        obs = {h: o["obs"] for h, o in seen.items()}
        views = []
        leads = [(l["name"], fv.lead_cutoff(night, l, tz), cfg["max_forecast_age_hours"]) for l in cfg["leads"]]
        leads.append(("newest chart", hi, 10 ** 6))
        for name, cut, age in leads:
            sid = fv.snapshot_for(db, cut, age)
            if sid is None:
                continue
            fetched = db.execute("SELECT fetched_utc FROM snapshots WHERE id=?", (sid,)).fetchone()[0]
            if name == "newest chart":
                cut = fetched  # its hours count from when it was seen
            rows = db.execute("SELECT valid_utc, rdps, ecmwf, hrrr, trans, night FROM forecasts WHERE snapshot_id=? "
                              "AND valid_utc >= ? AND valid_utc < ? ORDER BY valid_utc", (sid, lo, hi)).fetchall()
            hours = []
            for v, r, e, h, t, n in rows:
                d = {"valid": v, "rdps": r, "ecmwf": e, "hrrr": h, "trans": t}
                b = fv.blend(d, w)
                hours.append({"t": datetime.fromtimestamp(v, tz).strftime("%H"), "dark": bool(n), "after_cut": v > cut,
                              "rdps": fv.cloud_pct(r), "ecmwf": fv.cloud_pct(e), "hrrr": fv.cloud_pct(h),
                              "blend": None if b is None else round(b), "trans": t,
                              **obs_hour(seen.get(v, {}))})
            dark = [dict(zip(("valid", "rdps", "ecmwf", "hrrr", "trans"), (v, r, e, h, t)), obs=obs.get(v))
                    for v, r, e, h, t, n in rows if n and v > cut]
            views.append({"lead": name, "chart_seen": datetime.fromtimestamp(fetched, tz).strftime("%a %d %b %H:%M"),
                          "verdict": fv.display_verdict(dark, cfg) if dark else None, "hours": hours})
        return {"night": night_iso, "threshold": cfg["scoring"]["good_max_cloud"], "views": views,
                "has_stars": any(s.get("stars") is not None for s in seen.values()),
                "has_cd": any(s.get("cd_p") is not None for s in seen.values()),
                "star_ref": next((s["star_ref"] for s in seen.values() if s.get("star_ref")), None)}
    finally:
        db.close()


def obs_hour(s):
    """One hour's observations, rounded for the page, all as cloud % except the raw star count."""
    r = lambda x, n=0: None if x is None else round(x, n) if n else round(x)
    return {"obs": r(s.get("obs")), "driver": s.get("driver"), "sensor": r(s.get("sensor"), 1),
            "star_cloud": r(s.get("star_cloud")), "cd": r(s.get("cd_cloud")),
            "stars": r(s.get("stars")), "stars_max": s.get("stars_max"), "exposure": r(s.get("exposure"), 1)}


# ------------------------------------------------------------------------------------------------- server
def make_handler(src):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            b = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                if u.path == "/":
                    self.send(200, PAGE.read_text(encoding="utf-8"), "text/html")
                elif u.path == "/api/summary":
                    self.send(200, json.dumps(summary(src, int(q.get("days", ["60"])[0]))))
                elif u.path == "/api/night":
                    self.send(200, json.dumps(night_detail(src, q["date"][0])))
                else:
                    self.send(404, '{"error":"not found"}')
            except Exception as e:
                self.send(500, json.dumps({"error": str(e)}))

        def do_POST(self):
            if urlparse(self.path).path == "/api/refresh":
                err = src.refresh()
                self.send(200 if not err else 502, json.dumps({"error": err}))
            else:
                self.send(404, '{"error":"not found"}')
    return H


def main():
    ap = argparse.ArgumentParser(description="Browse forecast_verify results in a local web page.")
    ap.add_argument("source", help="host:path over SSH (e.g. orangesky.iot.thesmarts.ca:projects/forecast_verify), or a folder")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser")
    args = ap.parse_args()
    src = Source(args.source)
    print(f"Taking a snapshot from {args.source} ...")
    err = src.refresh()
    if err:
        if not src.db_path.exists():
            sys.exit(f"Couldn't read {args.source}: {err}")
        print(f"Couldn't refresh ({err}); showing the last snapshot.")
    url = f"http://127.0.0.1:{args.port}/"
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(src))
    print(f"Viewer at {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


PAGE = Path(__file__).resolve().parent / "viewer.html"  # read on each request

if __name__ == "__main__":
    main()
