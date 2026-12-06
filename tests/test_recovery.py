import base64
import io
import json
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path

import db as db_mod
import server


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original_db = server.DB
        self.addCleanup(setattr, server, "DB", original_db)
        server.DB = Path(directory.name) / "test.sqlite"
        with server.transaction() as db:
            db.executescript(server.SCHEMA)
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        http.renters = {"student": "test-password", "other": "other-password"}
        http.tokens = {"laptop-a": "token-a", "laptop-b": "token-b"}
        self.url = f"http://127.0.0.1:{http.server_port}"
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)

    def request(self, path, data=None, token=None, account="student:test-password"):
        renter = base64.b64encode(account.encode()).decode()
        request = urllib.request.Request(
            self.url + path, data=None if data is None else json.dumps(data).encode(),
            headers={"Authorization": f"Bearer {token}" if token else f"Basic {renter}",
                     "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response) if response.headers.get_content_type() == "application/json" else response.read()

    def test_interrupted_trial_credits_once(self):
        self.request("/api/jobs", {"rates": [0.001, 0.003], "epochs": 1})
        capabilities = {"gpu": "Test GPU", "mode": "container"}
        first = self.request("/api/worker/claim", capabilities, "token-a")["trial"]
        interrupted = self.request("/api/worker/claim", capabilities, "token-b")["trial"]
        metrics = {"accuracy": 0.94, "seconds": 5}
        self.request("/api/worker/finish", dict(first, **metrics), "token-a")
        with server.transaction() as db:
            db.execute("UPDATE trials SET lease=? WHERE id=?", (time.time() - 1, interrupted["id"]))
        replacement = self.request("/api/worker/claim", capabilities, "token-a")["trial"]
        self.assertEqual(replacement["id"], interrupted["id"])
        self.assertNotEqual(replacement["assignment"], interrupted["assignment"])
        with self.assertRaises(urllib.error.HTTPError) as stale:
            self.request("/api/worker/finish", dict(interrupted, **metrics), "token-b")
        with stale.exception:
            self.assertEqual(stale.exception.code, 409)
        for _ in range(2):
            self.request("/api/worker/finish", dict(replacement, **metrics), "token-a")
        state = self.request("/api/state")
        self.assertEqual(state["credits"], {"available": 98, "reserved": 0, "spent": 2})
        self.assertEqual([worker["earned"] for worker in state["workers"]], [2, 0])
        self.assertEqual([trial["attempts"] for trial in state["jobs"][0]["trials"]], [1, 2])

    def test_job_deadline_releases_unused_credits(self):
        self.request("/api/jobs", {"rates": [0.001], "epochs": 1})
        self.assertEqual(self.request("/api/state")["credits"]["reserved"], 1)
        with server.transaction() as db:
            db.execute("UPDATE jobs SET deadline=?", (time.time() - 1,))
        state = self.request("/api/state")
        self.assertEqual(state["jobs"][0]["trials"][0]["status"], "expired")
        self.assertEqual(state["credits"]["available"], 100)

    def test_renters_have_separate_jobs_and_credit_reservations(self):
        job = self.request("/api/jobs", {"rates": [0.001], "epochs": 1})["id"]
        account = "other:other-password"
        other = self.request("/api/state", account=account)
        self.assertEqual(other["jobs"], [])
        self.assertEqual(other["credits"]["available"], 100)
        with self.assertRaises(urllib.error.HTTPError) as forbidden:
            self.request(f"/api/cancel/{job}", {}, account=account)
        with forbidden.exception:
            self.assertEqual(forbidden.exception.code, 404)
        self.request(f"/api/cancel/{job}", {})
        owner = self.request("/api/state")
        self.assertEqual(owner["jobs"][0]["trials"][0]["status"], "cancelled")
        self.assertEqual(owner["credits"]["available"], 100)

    def test_render_capability_retry_and_artifact_settlement(self):
        job = self.request("/api/jobs", {"kind": "blender", "first": 11, "last": 12})["id"]
        capabilities = {"gpu": "Test GPU", "mode": "native"}
        default = self.request("/api/worker/claim", capabilities, "token-a")
        self.assertIsNone(default["trial"])
        capabilities["services"] = ["blender"]
        completed = self.request("/api/worker/claim", capabilities, "token-a")["trial"]
        interrupted = self.request("/api/worker/claim", capabilities, "token-b")["trial"]

        def chunk(name, data):
            return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

        image = b"\x89PNG\r\n\x1a\n"
        image += chunk(b"IHDR", struct.pack(">IIBBBBB", 640, 360, 8, 2, 0, 0, 0))
        image += chunk(b"IDAT", zlib.compress(bytes((640 * 3 + 1) * 360)))
        image += chunk(b"IEND", b"")
        result = {"png": base64.b64encode(image).decode(), "seconds": 2}
        self.request("/api/worker/finish", dict(completed, **result), "token-a")
        with server.transaction() as db:
            db.execute("UPDATE trials SET lease=? WHERE id=?", (time.time() - 1, interrupted["id"]))
        replacement = self.request("/api/worker/claim", capabilities, "token-a")["trial"]
        self.assertEqual(replacement["frame"], 12)
        self.assertNotEqual(replacement["assignment"], interrupted["assignment"])
        with self.assertRaises(urllib.error.HTTPError) as stale:
            self.request("/api/worker/finish", dict(interrupted, **result), "token-b")
        with stale.exception:
            self.assertEqual(stale.exception.code, 409)
        with self.assertRaises(urllib.error.HTTPError) as malformed:
            self.request("/api/worker/finish", dict(replacement, png="aW52YWxpZA==", seconds=2), "token-a")
        with malformed.exception:
            self.assertEqual(malformed.exception.code, 400)
        self.assertEqual(self.request("/api/state")["credits"]["spent"], 1)
        for _ in range(2):
            self.request("/api/worker/finish", dict(replacement, **result), "token-a")
        frame_path = f"/api/frames/{completed['id']}"
        self.assertEqual(self.request(frame_path), image)
        for path in (frame_path, f"/api/renders/{job}"):
            with self.assertRaises(urllib.error.HTTPError) as forbidden:
                self.request(path, account="other:other-password")
            with forbidden.exception:
                self.assertEqual(forbidden.exception.code, 404)
        retried = self.request("/api/state")["jobs"][0]["trials"][1]
        self.assertGreaterEqual(retried["recovery_seconds"], 1)

        with zipfile.ZipFile(io.BytesIO(self.request(f"/api/renders/{job}"))) as archive:
            self.assertEqual(archive.namelist(), ["frame-0011.png", "frame-0012.png"])
            self.assertEqual(archive.read("frame-0012.png"), image)
        self.assertEqual(self.request("/api/state")["credits"]["spent"], 2)

    def test_uploaded_scene_requires_container_and_matching_assignment(self):
        fixture = base64.b64encode(b"BLENDER-v450Test").decode()
        job = self.request("/api/jobs", {"kind": "blender", "first": 65, "last": 65,
                                         "input": {"name": "test.blend", "data": fixture}})["id"]
        base = {"gpu": "Test GPU", "mode": "native", "services": ["blender"]}
        self.assertIsNone(self.request("/api/worker/claim", base, "token-a")["trial"])
        with self.assertRaises(urllib.error.HTTPError) as denied:
            self.request("/api/worker/claim", dict(base, services=["blender-upload"]), "token-a")
        with denied.exception:
            self.assertEqual(denied.exception.code, 400)
        claim = self.request("/api/worker/claim",
                             dict(base, mode="container", services=["blender-upload"]), "token-b")["trial"]
        self.assertEqual(claim["frame"], 65)
        self.assertTrue(claim["custom"])
        with self.assertRaises(urllib.error.HTTPError) as denied:
            self.request("/api/worker/input", claim, "token-a")
        with denied.exception:
            self.assertEqual(denied.exception.code, 409)
        self.assertEqual(self.request("/api/worker/input", claim, "token-b")["data"], fixture)
        row = self.request("/api/state")["jobs"][0]
        self.assertEqual(row["input_name"], "test.blend")
        self.assertNotIn("input_data", row)
        self.request(f"/api/cancel/{job}", {})
        with server.read_only() as db:
            self.assertIsNone(db.execute("SELECT input_data FROM jobs WHERE id=?", (job,)).fetchone()[0])

    def test_csv_training_returns_an_owner_scoped_model(self):
        csv = Path(server.ROOT / "web/sample-classification.csv").read_bytes()
        job = {"rates": [0.01], "epochs": 1, "model": "linear",
               "input": {"name": "sample.csv", "data": base64.b64encode(csv).decode()}}
        self.request("/api/jobs", job)
        caps = {"gpu": "Test GPU", "mode": "native", "services": ["training"]}
        self.assertIsNone(self.request("/api/worker/claim", caps, "token-a")["trial"])
        claim = self.request("/api/worker/claim", dict(caps, services=["training-upload"]), "token-a")["trial"]
        self.assertEqual(claim["model"], "linear")
        self.assertEqual(base64.b64decode(self.request("/api/worker/input", claim, "token-a")["data"]), csv)
        model = {"architecture": "linear", "parameters": {"weight": [[0.4]]}}
        data = dict(claim, accuracy=0.8, seconds=1, model=model)
        for _ in range(2):
            self.request("/api/worker/finish", data, "token-a")
        endpoint = f"/api/models/{claim['id']}"
        self.assertEqual(json.loads(self.request(endpoint)), model)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            self.request(endpoint, account="other:other-password")
        with denied.exception:
            self.assertEqual(denied.exception.code, 404)
        self.assertEqual(self.request("/api/state")["credits"]["spent"], 1)

    def test_cancel_completed_or_repeated_cancel_preserves_ledger(self):
        completed_job = self.request("/api/jobs", {"rates": [0.001], "epochs": 1})["id"]
        capabilities = {"gpu": "Test GPU", "mode": "container"}
        trial = self.request("/api/worker/claim", capabilities, "token-a")["trial"]
        self.request("/api/worker/finish", dict(trial, accuracy=0.91, seconds=3), "token-a")

        state = self.request("/api/state")
        self.assertEqual(state["credits"], {"available": 99, "reserved": 0, "spent": 1})
        self.assertTrue(state["ledgerBalanced"])

        for _ in range(2):
            self.assertEqual(self.request(f"/api/cancel/{completed_job}", {}), {"ok": True})
            state = self.request("/api/state")
            self.assertEqual(state["jobs"][0]["trials"][0]["status"], "complete")
            self.assertEqual(state["credits"], {"available": 99, "reserved": 0, "spent": 1})
            self.assertTrue(state["ledgerBalanced"])

        queued_job = self.request("/api/jobs", {"rates": [0.003], "epochs": 1})["id"]
        self.assertEqual(self.request("/api/state")["credits"], {"available": 98, "reserved": 1, "spent": 1})
        for _ in range(2):
            self.assertEqual(self.request(f"/api/cancel/{queued_job}", {}), {"ok": True})
            state = self.request("/api/state")
            self.assertEqual(state["credits"], {"available": 99, "reserved": 0, "spent": 1})
            self.assertTrue(state["ledgerBalanced"])

    def test_max_attempts_fails_trial_and_restores_reserved_credits(self):
        self.request("/api/jobs", {"rates": [0.001], "epochs": 1})
        self.assertEqual(self.request("/api/state")["credits"], {"available": 99, "reserved": 1, "spent": 0})
        capabilities = {"gpu": "Test GPU", "mode": "container"}

        for attempt in range(1, 4):
            claimed = self.request("/api/worker/claim", capabilities, "token-a")["trial"]
            self.assertIsNotNone(claimed)
            with server.transaction() as db:
                db.execute("UPDATE trials SET lease=? WHERE id=?", (time.time() - 1, claimed["id"]))

        state = self.request("/api/state")
        trial = state["jobs"][0]["trials"][0]
        self.assertEqual(trial["status"], "failed")
        self.assertEqual(trial["attempts"], 3)
        self.assertEqual(trial["error"], "Worker lease expired")
        self.assertEqual(state["credits"], {"available": 100, "reserved": 0, "spent": 0})
        self.assertTrue(state["ledgerBalanced"])
        self.assertIsNone(self.request("/api/worker/claim", capabilities, "token-a")["trial"])


class DbLedgerTest(unittest.TestCase):
    def test_initialize_read_only_and_verify_all_ledgers(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "nested" / "ledger.sqlite"
            db_mod.initialize(db_path)
            db_mod.initialize(db_path)  # idempotent

            now = time.time()
            with db_mod.transaction(db_path) as db:
                db.execute(
                    "INSERT INTO jobs(id, created, deadline, kind, owner) VALUES (?, ?, ?, ?, ?)",
                    ("job-1", now, now + 60, "training", "alice"),
                )
                db.execute(
                    "INSERT INTO trials(job, rate, epochs, status, attempts, lease) VALUES (?, ?, ?, 'running', 3, ?)",
                    ("job-1", 0.001, 1, now - 1),
                )
                self.assertEqual(db_mod.balances(db, "alice"), {"available": 99, "reserved": 1, "spent": 0})
                self.assertTrue(db_mod.verify_all_ledgers(db))
                db_mod.expire(db, now)
                self.assertEqual(db_mod.balances(db, "alice"), {"available": 100, "reserved": 0, "spent": 0})
                self.assertTrue(db_mod.verify_all_ledgers(db))

            with db_mod.read_only(db_path) as db:
                row = db.execute("SELECT status, attempts FROM trials WHERE job=?", ("job-1",)).fetchone()
                self.assertEqual((row["status"], row["attempts"]), ("failed", 3))
                self.assertTrue(db_mod.verify_all_ledgers(db))
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("DELETE FROM jobs")


if __name__ == "__main__":
    unittest.main()
