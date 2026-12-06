import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

import scheduler
import server


class SchedulerAndCheckpointTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original_db = server.DB
        self.addCleanup(setattr, server, "DB", original_db)
        server.DB = Path(directory.name) / "sched.sqlite"
        with server.transaction() as db:
            db.executescript(server.SCHEMA)
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        http.renters = {"student": "test-password"}
        http.tokens = {"laptop-a": "token-a", "laptop-b": "token-b"}
        self.url = f"http://127.0.0.1:{http.server_port}"
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)

    def req(self, path, data=None, token=None):
        auth = f"Bearer {token}" if token else f"Basic {base64.b64encode(b'student:test-password').decode()}"
        request = urllib.request.Request(
            self.url + path,
            data=None if data is None else json.dumps(data).encode(),
            headers={"Authorization": auth, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)

    def test_placement_cost_prefers_low_churn_fast_uplink(self):
        trial = {"kind": "blender", "epochs": 1, "checkpoint_epoch": 0}
        fast_reliable = {"uplink_mbps": 50.0, "churn_rate": 0.0}
        slow_churny = {"uplink_mbps": 2.0, "churn_rate": 0.5}
        self.assertLess(scheduler.placement_cost(trial, fast_reliable), scheduler.placement_cost(trial, slow_churny))

    def test_ml_checkpoint_upload_and_resume_after_lease_expiry(self):
        self.req("/api/jobs", {"rates": [0.001], "epochs": 5})
        caps = {"gpu": "Test GPU", "mode": "native", "services": ["training"], "uplink_mbps": 25.0}
        first = self.req("/api/worker/claim", caps, "token-a")["trial"]
        ckpt_bytes = b"fake-pt-checkpoint-epoch-3"
        self.req("/api/worker/checkpoint", {
            "id": first["id"],
            "assignment": first["assignment"],
            "epoch": 3,
            "checkpoint_b64": base64.b64encode(ckpt_bytes).decode("ascii"),
        }, "token-a")

        # Simulate worker A dropping before finishing
        with server.transaction() as db:
            db.execute("UPDATE trials SET lease=? WHERE id=?", (time.time() - 1, first["id"]))

        resumed = self.req("/api/worker/claim", caps, "token-b")["trial"]
        self.assertEqual(resumed["id"], first["id"])
        self.assertEqual(resumed["checkpoint_epoch"], 3)
        self.assertEqual(base64.b64decode(resumed["checkpoint_b64"]), ckpt_bytes)

        self.req("/api/worker/finish", {
            "id": resumed["id"], "assignment": resumed["assignment"],
            "accuracy": 0.96, "seconds": 8.0, "uplink_mbps": 30.0,
        }, "token-b")

        state = self.req("/api/state")
        self.assertTrue(state["ledgerBalanced"])
        self.assertGreater(state["metrics"]["gor"], 0.0)
        self.assertEqual(state["metrics"]["checkpointsSaved"], 1)
        self.assertEqual(state["metrics"]["resumedCount"], 1)
        self.assertIsNotNone(state["metrics"]["meanPlacementCost"])
        self.assertEqual(state["jobs"][0]["trials"][0]["resumed_from_epoch"], 3)
        self.assertIsNotNone(state["jobs"][0]["trials"][0]["placement_cost"])
        self.assertEqual(state["jobs"][0]["trials"][0]["status"], "complete")
        self.assertEqual(state["workers"][1]["completedCount"], 1)

    def test_compute_metrics_returns_none_gor_when_idle(self):
        with server.transaction() as db:
            metrics = scheduler.compute_metrics(db)
            self.assertIsNone(metrics["gor"])
            self.assertEqual(metrics["totalCompleted"], 0)

    def test_select_trial_empty_services_returns_none(self):
        with server.transaction() as db:
            self.assertEqual(scheduler.select_trial(db, "laptop-a", []), (None, None))
            self.assertEqual(scheduler.select_trial(db, "laptop-a", None), (None, None))

    def test_checkpointed_trial_has_lower_placement_cost_than_fresh(self):
        profile = {"uplink_mbps": 20.0, "churn_rate": 0.1}
        fresh = {"kind": "training", "epochs": 5, "checkpoint_epoch": 0}
        checkpointed = {"kind": "training", "epochs": 5, "checkpoint_epoch": 3}
        self.assertLess(
            scheduler.placement_cost(checkpointed, profile),
            scheduler.placement_cost(fresh, profile),
        )
        # Zero epochs and checkpoint_epoch exceeding epochs should not crash or go negative
        over_ckpt = {"kind": "training", "epochs": 0, "checkpoint_epoch": 10}
        self.assertGreater(scheduler.placement_cost(over_ckpt, profile), 0.0)

    def test_worker_profile_clamps_uplink_and_smooths_churn(self):
        with server.transaction() as db:
            db.execute(
                "INSERT INTO workers (id, gpu, mode, seen, available, uplink_mbps, churn_events, total_claims) "
                "VALUES (?, 'GPU', 'native', 0, 1, ?, ?, ?)",
                ("w-one-fail", 50000.0, 1, 1),
            )
            db.execute(
                "INSERT INTO workers (id, gpu, mode, seen, available, uplink_mbps, churn_events, total_claims) "
                "VALUES (?, 'GPU', 'native', 0, 1, ?, ?, ?)",
                ("w-slow-clean", 0.1, 0, 5),
            )
            p_fail = scheduler.worker_profile(db, "w-one-fail")
            p_clean = scheduler.worker_profile(db, "w-slow-clean")
            self.assertEqual(p_fail["uplink_mbps"], 10000.0)
            self.assertAlmostEqual(p_fail["churn_rate"], 0.5)
            self.assertEqual(p_clean["uplink_mbps"], 0.5)
            self.assertEqual(p_clean["churn_rate"], 0.0)

    def test_select_trial_picks_best_scoring_queued_trial(self):
        with server.transaction() as db:
            now = time.time()
            db.execute(
                "INSERT INTO jobs (id, created, deadline, kind, owner) VALUES ('j1', ?, ?, 'training', 'student')",
                (now, now + 3600),
            )
            # Trial 1: fresh 5 epochs (cost ~20)
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, checkpoint_epoch) "
                "VALUES (1, 'j1', 0.001, 5, 'queued', 0)"
            )
            # Trial 2: checkpointed at epoch 4 of 5 (cost ~4) -> should be selected
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, checkpoint_epoch) "
                "VALUES (2, 'j1', 0.002, 5, 'queued', 4)"
            )
            # Trial 3: already complete, should be ignored
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, checkpoint_epoch) "
                "VALUES (3, 'j1', 0.003, 1, 'complete', 0)"
            )
            trial, score = scheduler.select_trial(db, "laptop-a", ["training"])
            self.assertIsNotNone(trial)
            self.assertEqual(trial["id"], 2)
            self.assertIsNotNone(score)

    def test_compute_metrics_handles_failed_cancelled_expired_and_recovered(self):
        with server.transaction() as db:
            now = time.time()
            db.execute(
                "INSERT INTO jobs (id, created, deadline, kind, owner) VALUES ('j1', ?, ?, 'training', 'student')",
                (now, now + 3600),
            )
            # Complete trial with 1 retry and recovery latency
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, attempts, seconds, recovery_seconds) "
                "VALUES (1, 'j1', 0.001, 2, 'complete', 2, 10.0, 4.0)"
            )
            # Complete trial with NULL seconds/recovery_seconds
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, attempts, seconds, recovery_seconds) "
                "VALUES (2, 'j1', 0.002, 2, 'complete', 1, NULL, NULL)"
            )
            # Failed trial with 1 attempt
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, attempts, seconds, recovery_seconds) "
                "VALUES (3, 'j1', 0.003, 2, 'failed', 1, NULL, NULL)"
            )
            # Cancelled trial with NULL attempts
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, attempts, seconds, recovery_seconds) "
                "VALUES (4, 'j1', 0.004, 2, 'cancelled', 0, NULL, NULL)"
            )
            # Expired trial with 1 attempt and recovery latency
            db.execute(
                "INSERT INTO trials (id, job, rate, epochs, status, attempts, seconds, recovery_seconds) "
                "VALUES (5, 'j1', 0.005, 2, 'expired', 1, NULL, 6.0)"
            )
            metrics = scheduler.compute_metrics(db)
            # goodput = 10.0; wasted_attempts = (2-1) + (1-1) + 1 + 0 + 1 = 3; overhead = 6.0
            # gor = 10.0 / 16.0 * 100 = 62.5
            self.assertEqual(metrics["gor"], 62.5)
            self.assertEqual(metrics["meanRecoverySeconds"], 5.0)
            self.assertEqual(metrics["recoveredCount"], 2)
            self.assertEqual(metrics["totalCompleted"], 2)


if __name__ == "__main__":
    unittest.main()
