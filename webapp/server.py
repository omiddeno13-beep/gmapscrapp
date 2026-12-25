#!/usr/bin/env python3
"""Web UI server for the Google Maps Deep Scrape pipeline.

Stdlib-only HTTP server (no Flask needed) that wraps the existing CLI
scripts in `scripts/` behind a small JSON API and serves the single-file
frontend in `webapp/index.html`.

Run:  .venv/bin/python webapp/server.py --port 8000
Binds 0.0.0.0 so it is reachable through the sandbox live-preview proxy.

API:
  GET  /                              -> index.html
  GET  /api/health                    -> {"ok": true, ...}
  POST /api/prepare                   -> build locations.json for a new job
  POST /api/scrape                    -> start pilot/full scrape (mock|real)
  GET  /api/jobs/<id>/status          -> process state + log tail
  GET  /api/jobs/<id>/results         -> CSV rows (JSON, capped)
  GET  /api/jobs/<id>/download        -> results CSV file
  POST /api/jobs/<id>/analyze        -> pilot_analyze.py output
  POST /api/jobs/<id>/filter-stats    -> post_filter.py stats output
  POST /api/jobs/<id>/filter-drop     -> post_filter.py drop (dry-run default)

Jobs live in runs/<job_id>/. The RapidAPI key (real mode) is only passed
to the scraper subprocess via its environment — never written to disk,
never logged, never committed.
"""

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
WEBAPP = Path(__file__).resolve().parent
RUNS = ROOT / "runs"

PROCESSES = {}          # job_id -> subprocess.Popen
PROC_LOCK = threading.Lock()
JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

MOCK_RUNNER_TMPL = '''#!/usr/bin/env python3
"""Generated mock-mode runner: real scraper engine, fake RapidAPI responses."""
import importlib.util, json, sys
from pathlib import Path

CONFIG = json.loads(PORT_CONFIG_JSON)


def place(bid, name, types, lat, lng, **kw):
    p = {"business_id": bid, "name": name, "website": "https://example.com",
         "full_address": "123 Main St, Philadelphia, PA 19101", "city": "Philadelphia",
         "types": types, "description": "Mock result from offline demo mode.",
         "rating": 4.5, "review_count": 42, "is_claimed": True, "verified": True,
         "latitude": lat + 0.01, "longitude": lng + 0.01,
         "place_link": "https://example.com/" + bid}
    p.update(kw)
    return p


def fake_search_maps(query, lat, lng, offset=0):
    tag = "%s,%s" % (round(lat, 3), round(lng, 3))
    if offset == 20:
        return [place("extra-%s-%d" % (tag, i), "Extra %d" % i, ["Dentist"], lat, lng) for i in range(2)]
    places = [place("shared-%s" % tag, "Shared Dental", ["Dentist"], lat, lng),
              place("uniq-%s-%s" % (query, tag), "Unique for " + query, ["Dental clinic"], lat, lng),
              place("closed-%s" % tag, "Permanently Closed LLC", ["Dentist"], lat, lng,
                    is_permanently_closed=True)]
    if query == "dentist":
        places.append(place("hotel-%s" % tag, "Hotel Pennsylvania", ["Hotel"], lat, lng))
    if query == "dental clinic":
        places = [place("clinic-%s-%d" % (tag, i), "Clinic %d" % i, ["Dental clinic"], lat, lng)
                  for i in range(20)]
    return places


spec = importlib.util.spec_from_file_location("scraper", CONFIG["scraper_path"])
scraper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scraper)
scraper.PROJECT_NAME = CONFIG["project_name"]
scraper.LOCATIONS_FILE = CONFIG["locations_file"]
scraper.OUTPUT_DIR = CONFIG["output_dir"]
scraper.SEARCH_QUERIES = CONFIG["queries"]
scraper.COUNTRY = CONFIG["country"]
scraper.REGION = None
scraper.PILOT_KEYS = CONFIG.get("pilot_keys") or []
scraper.REQ_DELAY = 0
scraper.search_maps = fake_search_maps
sys.argv = ["scraper.py"] + CONFIG["argv"]
scraper.main()
'''


def job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.match(job_id or ""):
        raise ValueError("bad job id")
    d = (RUNS / job_id).resolve()
    if RUNS.resolve() not in d.parents and d != RUNS.resolve():
        raise ValueError("bad job id")
    return d


def new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def find_results_csv(d: Path, prefer_pilot: bool = False) -> Path | None:
    pilot = sorted(d.glob("pilot_*_results.csv"))
    full = sorted(d.glob("*_results.csv"))
    ordered = (pilot + full) if prefer_pilot else (full + pilot)
    for p in ordered:
        if p.name.startswith("pilot_") and not prefer_pilot and full and p not in full:
            continue
        return p
    return (pilot + full)[0] if (pilot + full) else None


def read_meta(d: Path) -> dict:
    f = d / "job.json"
    return json.loads(f.read_text()) if f.exists() else {}


def write_meta(d: Path, meta: dict):
    (d / "job.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))


class Handler(BaseHTTPRequestHandler):
    server_version = "GMapScrapeWeb/1.0"

    # --- helpers ------------------------------------------------------
    def log_message(self, fmt, *args):  # keep console quiet-ish
        sys.stderr.write("[web] %s - %s\n" % (self.address_string(), fmt % args))

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, status=200, ctype="text/plain; charset=utf-8"):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n == 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def run_script(self, args, cwd=None):
        out = subprocess.run([sys.executable, *args], cwd=cwd,
                             capture_output=True, text=True, timeout=600)
        return out.returncode, (out.stdout + out.stderr).strip()

    # --- routing ------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?")[0]
        try:
            if path in ("/", "/index.html"):
                html = (WEBAPP / "index.html").read_text(encoding="utf-8")
                return self.send_text(html, ctype="text/html; charset=utf-8")
            if path == "/api/health":
                return self.send_json({"ok": True, "service": "google-maps-deep-scrape-web",
                                       "rapidapi_key_in_server_env": bool(__import__("os").environ.get("RAPIDAPI_KEY"))})
            m = re.match(r"^/api/jobs/([^/]+)/status$", path)
            if m:
                return self.handle_status(m.group(1))
            m = re.match(r"^/api/jobs/([^/]+)/results$", path)
            if m:
                return self.handle_results(m.group(1))
            m = re.match(r"^/api/jobs/([^/]+)/download$", path)
            if m:
                return self.handle_download(m.group(1))
            return self.send_json({"error": "not found"}, 404)
        except Exception as exc:  # never leak a stack trace to the browser
            return self.send_json({"error": str(exc)}, 500)

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            body = self.read_json()
            if path == "/api/prepare":
                return self.handle_prepare(body)
            if path == "/api/scrape":
                return self.handle_scrape(body)
            m = re.match(r"^/api/jobs/([^/]+)/analyze$", path)
            if m:
                return self.handle_analyze(m.group(1), body)
            m = re.match(r"^/api/jobs/([^/]+)/filter-stats$", path)
            if m:
                return self.handle_filter_stats(m.group(1))
            m = re.match(r"^/api/jobs/([^/]+)/filter-drop$", path)
            if m:
                return self.handle_filter_drop(m.group(1), body)
            return self.send_json({"error": "not found"}, 404)
        except Exception as exc:
            return self.send_json({"error": str(exc)}, 500)

    # --- endpoints ----------------------------------------------------
    def handle_prepare(self, body):
        mode = body.get("mode", "us-zips")
        jid = new_job_id()
        d = RUNS / jid
        d.mkdir(parents=True, exist_ok=True)
        out_file = d / "locations.json"
        meta = {"id": jid, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "mode": mode}
        script = str(SCRIPTS / "prepare_locations.py")

        if mode == "us-zips":
            states = (body.get("states") or "").strip()
            min_pop = int(body.get("min_pop") or 5000)
            args = [script, "us-zips", "--min-pop", str(min_pop), "--output", str(out_file)]
            if states:
                args += ["--states", states]
            rc, output = self.run_script(args)
            meta["params"] = {"states": states, "min_pop": min_pop}
        elif mode == "cities":
            csv_text = (body.get("cities_csv") or "").strip()
            if not csv_text:
                return self.send_json({"error": "متن CSV شهرها خالی است"}, 400)
            csv_file = d / "cities.csv"
            csv_file.write_text(csv_text, encoding="utf-8")
            country = (body.get("country") or "nl").strip() or "nl"
            args = [script, "cities", "--csv-in", str(csv_file), "--country", country,
                    "--output", str(out_file)]
            header = csv_text.splitlines()[0].lower() if csv_text else ""
            if "lat" in header and ("lng" in header or "lon" in header):
                args.append("--skip-geocode")
            rc, output = self.run_script(args)
            meta["params"] = {"country": country}
        elif mode in ("sample-uk", "sample-us"):
            src = ROOT / "examples" / ("uk-music-venues" if mode == "sample-uk" else "us-psychiatric-clinics") / "locations.sample.json"
            shutil.copy(src, out_file)
            meta["params"] = {"sample": mode}
            rc, output = 0, f"نمونه آماده کپی شد: {src.name}"
        else:
            return self.send_json({"error": "mode نامعتبر"}, 400)

        if rc != 0 or not out_file.exists():
            return self.send_json({"error": "ساخت locations.json شکست خورد", "output": output, "job_id": jid}, 400)

        data = json.loads(out_file.read_text(encoding="utf-8"))
        locations = data.get("locations", []) if isinstance(data, dict) else data
        meta["locations_count"] = len(locations)
        meta["metadata"] = data.get("metadata", {}) if isinstance(data, dict) else {}
        write_meta(d, meta)
        return self.send_json({"job_id": jid, "count": len(locations),
                               "preview": locations[:10], "output": output, "metadata": meta["metadata"]})

    def handle_scrape(self, body):
        jid = body.get("job_id") or ""
        try:
            d = job_dir(jid)
        except ValueError:
            return self.send_json({"error": "job_id نامعتبر — ابتدا لوکیشن آماده کنید"}, 400)
        if not (d / "locations.json").exists():
            return self.send_json({"error": "locations.json در این جاب وجود ندارد — ابتدا مرحله ۱ را اجرا کنید"}, 400)

        with PROC_LOCK:
            proc = PROCESSES.get(jid)
            if proc and proc.poll() is None:
                return self.send_json({"error": "یک اجرای دیگر برای این جاب در حال انجام است"}, 409)

        queries = [q.strip() for q in (body.get("queries") or []) if str(q).strip()]
        if not queries:
            return self.send_json({"error": "حداقل یک کوئری جستجو لازم است"}, 400)
        project = re.sub(r"[^A-Za-z0-9_]", "_", body.get("project_name") or "web_scrape") or "web_scrape"
        run_type = body.get("run_type") if body.get("run_type") in ("pilot", "full") else "pilot"
        mode = body.get("mode") if body.get("mode") in ("mock", "real") else "mock"
        workers = max(1, min(10, int(body.get("workers") or 3)))
        country = (body.get("country") or "").strip() or None
        argv = (["--pilot"] if run_type == "pilot" else []) + ["--workers", str(workers)]

        meta = read_meta(d)
        meta.update({"project_name": project, "queries": queries, "country": country,
                     "scrape_mode": mode, "run_type": run_type, "workers": workers})
        write_meta(d, meta)

        log_path = d / "scrape.log"
        env = dict(__import__("os").environ)
        if mode == "mock":
            config = {"scraper_path": str(SCRIPTS / "scraper.py"), "project_name": project,
                      "locations_file": str((d / "locations.json").resolve()),
                      "output_dir": str(d.resolve()), "queries": queries,
                      "country": country, "pilot_keys": [], "argv": argv}
            runner = d / "mock_runner.py"
            runner.write_text(MOCK_RUNNER_TMPL.replace("PORT_CONFIG_JSON", repr(json.dumps(config))), encoding="utf-8")
            env["RAPIDAPI_KEY"] = "mock-offline-key"
            cmd = [sys.executable, "-u", str(runner)]
        else:
            api_key = (body.get("api_key") or "").strip()
            if not api_key:
                return self.send_json({"error": "در حالت واقعی، کلید RapidAPI لازم است (فقط در همین فرم وارد کنید؛ ذخیره یا لاگ نمی‌شود)"}, 400)
            src_text = (SCRIPTS / "scraper.py").read_text(encoding="utf-8")
            src_text = re.sub(r'PROJECT_NAME\s*=\s*"[^"]*"', f'PROJECT_NAME = {project!r}', src_text, count=1)
            src_text = re.sub(r'COUNTRY\s*=\s*"[^"]*"', f'COUNTRY = {country!r}', src_text, count=1)
            src_text = re.sub(r'SEARCH_QUERIES\s*=\s*\[.*?\]', "SEARCH_QUERIES = " + repr(queries),
                              src_text, count=1, flags=re.S)
            src_text = re.sub(r'PILOT_KEYS\s*=\s*\[.*?\]', "PILOT_KEYS = []", src_text, count=1, flags=re.S)
            project_script = d / f"{project}.py"
            project_script.write_text(src_text, encoding="utf-8")
            env["RAPIDAPI_KEY"] = api_key  # in-memory only, subprocess env
            cmd = [sys.executable, "-u", str(project_script), *argv]

        log_f = open(log_path, "ab")
        proc = subprocess.Popen(cmd, cwd=str(d), env=env, stdout=log_f, stderr=subprocess.STDOUT)
        with PROC_LOCK:
            PROCESSES[jid] = proc
        return self.send_json({"job_id": jid, "pid": proc.pid, "mode": mode, "run_type": run_type,
                               "message": "اجرا شروع شد؛ لاگ را دنبال کنید"})

    def handle_status(self, jid):
        d = job_dir(jid)
        with PROC_LOCK:
            proc = PROCESSES.get(jid)
        running = bool(proc and proc.poll() is None)
        log_path = d / "scrape.log"
        tail = ""
        if log_path.exists():
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = "\n".join(lines[-200:])
        csv_file = find_results_csv(d, prefer_pilot=True)
        return self.send_json({"job_id": jid, "running": running,
                               "exit_code": (None if running or proc is None else proc.poll()),
                               "log_tail": tail, "meta": read_meta(d),
                               "results_file": csv_file.name if csv_file else None,
                               "results_rows": (sum(1 for _ in open(csv_file)) - 1) if csv_file else 0})

    def handle_results(self, jid):
        d = job_dir(jid)
        csv_file = find_results_csv(d, prefer_pilot=True)
        if not csv_file:
            return self.send_json({"error": "هنوز فایل نتیجه CSV ساخته نشده است", "rows": [], "total": 0}, 404)
        with open(csv_file, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            fields = reader.fieldnames or []
        limit = 100
        return self.send_json({"file": csv_file.name, "total": len(rows), "fields": fields,
                               "rows": rows[:limit]})

    def handle_download(self, jid):
        d = job_dir(jid)
        csv_file = find_results_csv(d, prefer_pilot=True)
        if not csv_file:
            return self.send_json({"error": "فایل نتیجه‌ای وجود ندارد"}, 404)
        body = csv_file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{csv_file.name}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_analyze(self, jid, body):
        d = job_dir(jid)
        csv_file = find_results_csv(d, prefer_pilot=True)
        if not csv_file:
            return self.send_json({"error": "فایل CSV برای تحلیل وجود ندارد"}, 404)
        meta = read_meta(d)
        args = [str(SCRIPTS / "pilot_analyze.py"), "--csv", str(csv_file)]
        if meta.get("queries"):
            args += ["--queries", str(len(meta["queries"]))]
        rc, output = self.run_script(args)
        return self.send_json({"returncode": rc, "output": output, "file": csv_file.name})

    def handle_filter_stats(self, jid):
        d = job_dir(jid)
        csv_file = find_results_csv(d, prefer_pilot=True)
        if not csv_file:
            return self.send_json({"error": "فایل CSV وجود ندارد"}, 404)
        rc, output = self.run_script([str(SCRIPTS / "post_filter.py"), "stats", str(csv_file)])
        return self.send_json({"returncode": rc, "output": output})

    def handle_filter_drop(self, jid, body):
        d = job_dir(jid)
        csv_file = find_results_csv(d, prefer_pilot=True)
        if not csv_file:
            return self.send_json({"error": "فایل CSV وجود ندارد"}, 404)
        types = (body.get("primary_types") or "").strip()
        if not types:
            return self.send_json({"error": "نام نوع (primary type) را وارد کنید، مثلاً Hotel"}, 400)
        args = [str(SCRIPTS / "post_filter.py"), "drop", str(csv_file), "--primary-types", types]
        if body.get("apply"):
            args.append("--apply")
        rc, output = self.run_script(args)
        return self.send_json({"returncode": rc, "output": output, "applied": bool(body.get("apply"))})


def main():
    ap = argparse.ArgumentParser(description="Google Maps Deep Scrape web UI")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    RUNS.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Web UI listening on http://{args.host}:{args.port}  (runs dir: {RUNS})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
