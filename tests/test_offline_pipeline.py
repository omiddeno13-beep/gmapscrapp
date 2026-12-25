#!/usr/bin/env python3
"""Offline end-to-end smoke test for the whole scrape pipeline.

No network and no real RapidAPI key are used: `scraper.search_maps` is
monkeypatched with a deterministic fake, then the real downstream tools
(`pilot_analyze.py`, `post_filter.py`) are run against the CSV the scraper
actually produced.

Run:  python3 tests/test_offline_pipeline.py
"""

import csv
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

os.environ.setdefault("RAPIDAPI_KEY", "test-dummy-key")


def load_scraper():
    spec = importlib.util.spec_from_file_location("scraper_under_test", SCRIPTS / "scraper.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def place(bid, name, types, lat, lng, **kw):
    p = {
        "business_id": bid,
        "name": name,
        "website": "https://example.com",
        "full_address": "123 Main St, Philadelphia, PA 19101",
        "city": "Philadelphia",
        "types": types,
        "description": "A place.",
        "rating": 4.5,
        "review_count": 42,
        "is_claimed": True,
        "verified": True,
        "latitude": lat + 0.01,
        "longitude": lng + 0.01,
        "place_link": f"https://example.com/{bid}",
    }
    p.update(kw)
    return p


def fake_search_maps(query, lat, lng, offset=0):
    """Deterministic fake API. Exercises dedup, closed-filter and offset-20."""
    tag = f"{round(lat, 3)},{round(lng, 3)}"
    if offset == 20:
        return [place(f"extra-{tag}-{i}", f"Extra {i}", ["Dentist"], lat, lng) for i in range(2)]

    places = [
        # Same business_id for every query at this point -> dedup must keep 1.
        place(f"shared-{tag}", "Shared Dental", ["Dentist"], lat, lng),
        place(f"uniq-{query}-{tag}", f"Unique for {query}", ["Dental clinic"], lat, lng),
        place(f"closed-{tag}", "Permanently Closed LLC", ["Dentist"], lat, lng,
              is_permanently_closed=True),
    ]
    if query == "dentist":
        places.append(place(f"hotel-{tag}", "Hotel Pennsylvania", ["Hotel"], lat, lng))

    if query == "dental clinic":
        # 20 rows at offset=0 triggers the offset=20 pagination call.
        places = [place(f"clinic-{tag}-{i}", f"Clinic {i}", ["Dental clinic"], lat, lng)
                  for i in range(20)]
    return places


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gmaps_smoke_"))
        locations = [
            {"key": "19101", "name": "Philadelphia", "state": "PA",
             "lat": 39.95, "lng": -75.16, "population": 50000, "grid_dim": 1},
            {"key": "07001", "name": "Avenel", "state": "NJ",
             "lat": 40.58, "lng": -74.27, "population": 13260, "grid_dim": 2},  # grid!
            {"key": "27610", "name": "Raleigh", "state": "NC",
             "lat": 35.77, "lng": -78.63, "population": 60930, "grid_dim": 1},
        ]
        (self.tmp / "locations.json").write_text(json.dumps({"locations": locations}))

    def run_scraper_pilot(self):
        scraper = load_scraper()
        scraper.PROJECT_NAME = "smoke"
        scraper.LOCATIONS_FILE = str(self.tmp / "locations.json")
        scraper.OUTPUT_DIR = str(self.tmp)
        scraper.SEARCH_QUERIES = ["dentist", "dental clinic"]
        scraper.PILOT_KEYS = []
        scraper.REQ_DELAY = 0
        scraper.CHECKPOINT_EVERY = 2
        scraper.search_maps = fake_search_maps

        argv = sys.argv
        sys.argv = ["scraper.py", "--pilot", "--workers", "3"]
        try:
            scraper.main()
        finally:
            sys.argv = argv
        return self.tmp / "pilot_smoke_results.csv"

    def test_scraper_end_to_end_offline(self):
        csv_path = self.run_scraper_pilot()
        self.assertTrue(csv_path.exists(), "pilot CSV was not created")

        with open(csv_path, newline="") as f:
            rows = list(csv.DictReader(f))

        self.assertGreater(len(rows), 0, "pilot produced no rows")
        bids = [r["business_id"] for r in rows]
        self.assertEqual(len(bids), len(set(bids)), "duplicate business_ids in CSV")
        self.assertFalse(any("closed" in b for b in bids), "closed business leaked into CSV")
        self.assertTrue(any(b.startswith("shared-") for b in bids))
        self.assertTrue(any(b.startswith("extra-") for b in bids),
                        "offset=20 pagination result missing")
        self.assertTrue(any(b.startswith("hotel-") for b in bids))

        # Safety-stack artifacts
        self.assertTrue((self.tmp / "pilot_smoke_progress.json").exists())
        self.assertTrue((self.tmp / "pilot_smoke_seen_ids.txt").exists())
        self.assertTrue((self.tmp / "pilot_smoke_run_status.txt").exists())
        self.assertFalse((self.tmp / "pilot_smoke.lock").exists(), "lock file not released")

        progress = json.loads((self.tmp / "pilot_smoke_progress.json").read_text())
        self.assertGreater(progress["api_calls_made"], 0)
        self.assertEqual(progress["rows_written"], len(rows))

    def test_downstream_tools_on_real_output(self):
        csv_path = self.run_scraper_pilot()
        py = sys.executable

        out = subprocess.run(
            [py, str(SCRIPTS / "pilot_analyze.py"), "--csv", str(csv_path), "--queries", "2"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("PILOT ANALYSIS", out.stdout)

        out = subprocess.run(
            [py, str(SCRIPTS / "post_filter.py"), "stats", str(csv_path)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Total rows:", out.stdout)

        # dry-run drop must not modify; --apply drop must; undo must restore
        before = csv_path.read_text()
        out = subprocess.run(
            [py, str(SCRIPTS / "post_filter.py"), "drop", str(csv_path),
             "--primary-types", "Hotel"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(csv_path.read_text(), before, "dry-run drop modified the CSV!")

        out = subprocess.run(
            [py, str(SCRIPTS / "post_filter.py"), "drop", str(csv_path),
             "--primary-types", "Hotel", "--apply"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        with open(csv_path, newline="") as f:
            remaining_types = {(r.get("types") or "").split(" | ")[0] for r in csv.DictReader(f)}
        self.assertNotIn("Hotel", remaining_types)

        out = subprocess.run(
            [py, str(SCRIPTS / "post_filter.py"), "undo", str(csv_path), "--apply"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(csv_path.read_text(), before, "undo did not restore the CSV")

    def test_prepare_locations_us_zips(self):
        out_file = self.tmp / "locs.json"
        out = subprocess.run(
            [sys.executable, str(SCRIPTS / "prepare_locations.py"), "us-zips",
             "--states", "PA", "--min-pop", "50000", "--output", str(out_file)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out_file.read_text())
        self.assertGreater(data["metadata"]["count"], 0)
        for loc in data["locations"]:
            self.assertEqual(loc["state"], "PA")
            self.assertGreaterEqual(loc["population"], 50000)

    def test_help_and_dry_run_without_api_key(self):
        env = {k: v for k, v in os.environ.items() if k != "RAPIDAPI_KEY"}
        outputs = {}
        for args in (["--help"], ["--dry-run"]):
            out = subprocess.run(
                [sys.executable, str(SCRIPTS / "scraper.py"), *args],
                cwd=str(self.tmp), env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, f"{args}: {out.stdout} {out.stderr}")
            outputs[args[0]] = out.stdout + out.stderr
        self.assertIn("usage:", outputs["--help"])
        self.assertIn("[dry-run]", outputs["--dry-run"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
