import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import security
import server
import worker


class SecurityTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original_db = server.DB
        self.addCleanup(setattr, server, "DB", original_db)
        server.DB = Path(directory.name) / "security.sqlite"
        with server.transaction() as db:
            db.executescript(server.SCHEMA)
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        http.renters = {"student": "test-password"}
        http.tokens = {"laptop-a": "token-a"}
        http.require_attestation = True
        self.http = http
        self.url = f"http://127.0.0.1:{http.server_port}"
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)

    def req(self, path, data=None, token=None, account="student:test-password"):
        auth = f"Bearer {token}" if token else f"Basic {base64.b64encode(account.encode()).decode()}"
        request = urllib.request.Request(
            self.url + path,
            data=None if data is None else json.dumps(data).encode(),
            headers={"Authorization": auth, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)

    def build_attestation(self, token="token-a", override_digests=None, override_sig=None):
        challenge = self.req("/api/worker/challenge", token=token)
        claims = {
            "worker": challenge["worker"],
            "nonce": challenge["nonce"],
            "gpu": "Test RTX",
            "mode": "container",
            "services": ["training"],
            "digests": override_digests or security.expected_workload_digests(),
            "timestamp": time.time(),
        }
        claims["signature"] = override_sig or security.sign_evidence(token, claims)
        return claims

    def test_rats_attestation_verified_and_logged(self):
        evidence = self.build_attestation()
        resp = self.req("/api/worker/claim", {
            "gpu": "Test RTX", "mode": "container", "services": ["training"], "attestation": evidence
        }, token="token-a")
        self.assertIsNone(resp["trial"])
        state = self.req("/api/state")
        self.assertTrue(state["workers"][0]["attested"])
        self.assertEqual(state["securityEvents"][0]["event_type"], "attestation_verified")

    def test_rejects_unattested_forged_replayed_and_tampered(self):
        # 1. Missing attestation when required
        with self.assertRaises(urllib.error.HTTPError) as missing:
            self.req("/api/worker/claim", {"gpu": "Test RTX", "mode": "container"}, token="token-a")
        with missing.exception:
            self.assertEqual(missing.exception.code, 403)

        # 2. Forged signature
        bad_sig = self.build_attestation(override_sig="0" * 64)
        with self.assertRaises(urllib.error.HTTPError) as forged:
            self.req("/api/worker/claim", {"gpu": "Test RTX", "mode": "container", "attestation": bad_sig}, token="token-a")
        with forged.exception:
            self.assertEqual(forged.exception.code, 403)

        # 3. Tampered workload digest
        bad_digest = self.build_attestation(override_digests={"train.py": "deadbeef", "render_blender.py": "deadbeef"})
        with self.assertRaises(urllib.error.HTTPError) as tampered:
            self.req("/api/worker/claim", {"gpu": "Test RTX", "mode": "container", "attestation": bad_digest}, token="token-a")
        with tampered.exception:
            self.assertEqual(tampered.exception.code, 403)

        # 4. Nonce replay rejected
        good = self.build_attestation()
        self.req("/api/worker/claim", {"gpu": "Test RTX", "mode": "container", "attestation": good}, token="token-a")
        with self.assertRaises(urllib.error.HTTPError) as replay:
            self.req("/api/worker/claim", {"gpu": "Test RTX", "mode": "container", "attestation": good}, token="token-a")
        with replay.exception:
            self.assertEqual(replay.exception.code, 403)

    def test_auth_failure_rate_limit(self):
        self.http.limiter = security.RateLimiter(window=60, limit=2)
        for expected_code in (401, 401, 429):
            with self.assertRaises(urllib.error.HTTPError) as err:
                self.req("/api/state", account="student:wrong-password")
            with err.exception:
                self.assertEqual(err.exception.code, expected_code)

    def test_worker_client_attested_claim_and_uplink_measurement(self):
        self.req("/api/jobs", {"rates": [0.001], "epochs": 1})
        client = worker.Client(self.url, "token-a")
        caps = {"gpu": "Test RTX", "mode": "native", "services": ["training"]}
        claimed = client.post("claim", client.attested_capabilities(caps))["trial"]
        self.assertIsNotNone(claimed)
        large_ckpt = base64.b64encode(b"x" * 2048).decode("ascii")
        client.post("checkpoint", {"id": claimed["id"], "assignment": claimed["assignment"], "epoch": 1, "checkpoint_b64": large_ckpt})
        self.assertIsNotNone(client.uplink_mbps)
        client.post("finish", {"id": claimed["id"], "assignment": claimed["assignment"], "accuracy": 0.95, "seconds": 1.2, "uplink_mbps": client.uplink_mbps})
        state = self.req("/api/state")
        self.assertTrue(state["workers"][0]["attested"])
        self.assertGreater(state["workers"][0]["uplink_mbps"], 0.0)

    def test_rejects_outer_capability_mismatch_and_accepts_json_charset(self):
        # Signed evidence says gpu='Test RTX', outer body claims 'Fake 4090'
        evidence = self.build_attestation()
        with self.assertRaises(urllib.error.HTTPError) as mismatch:
            self.req("/api/worker/claim", {
                "gpu": "Fake 4090", "mode": "container", "services": ["training"], "attestation": evidence
            }, token="token-a")
        with mismatch.exception:
            self.assertEqual(mismatch.exception.code, 403)

        # Content-Type with charset=utf-8 is accepted on POST /api/jobs
        auth = f"Basic {base64.b64encode(b'student:test-password').decode()}"
        request = urllib.request.Request(
            self.url + "/api/jobs",
            data=json.dumps({"rates": [0.001], "epochs": 1}).encode(),
            headers={"Authorization": auth, "Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)

        # Trailing stderr warnings after metrics JSON do not break parse_training_metrics
        logs = '{"event":"checkpoint","epoch":1}\n{"accuracy": 0.97, "seconds": 3.4}\nUserWarning: CUDA teardown\n'
        parsed = worker.parse_training_metrics(logs)
        self.assertEqual(parsed, {"accuracy": 0.97, "seconds": 3.4})
        self.assertIsNone(worker.parse_training_metrics("UserWarning: no json here\n"))

    def test_session_cookie_login_logout_and_public_ui(self):
        # Root HTML loads cleanly without Basic Auth modal
        with urllib.request.urlopen(self.url + "/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn(b"Sign in to workspace", resp.read())

        # UI fetch on /api/state gets 401 without WWW-Authenticate header
        ui_req = urllib.request.Request(self.url + "/api/state", headers={"X-InterCompute-UI": "1"})
        with self.assertRaises(urllib.error.HTTPError) as ui_err:
            urllib.request.urlopen(ui_req, timeout=5)
        with ui_err.exception:
            self.assertEqual(ui_err.exception.code, 401)
            self.assertIsNone(ui_err.exception.headers.get("WWW-Authenticate"))

        # Login issues signed HttpOnly cookie
        login_req = urllib.request.Request(
            self.url + "/api/login",
            data=json.dumps({"username": "student", "password": "test-password"}).encode(),
            headers={"Content-Type": "application/json", "X-InterCompute-UI": "1"},
        )
        with urllib.request.urlopen(login_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            set_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("intercompute_session=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        # Cookie authenticates /api/state
        authed_req = urllib.request.Request(self.url + "/api/state", headers={"Cookie": cookie_pair})
        with urllib.request.urlopen(authed_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.load(resp)["user"], "student")

        # Logout clears cookie
        logout_req = urllib.request.Request(
            self.url + "/api/logout", data=b"{}", headers={"Content-Type": "application/json", "Cookie": cookie_pair}
        )
        with urllib.request.urlopen(logout_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("Max-Age=0", resp.headers.get("Set-Cookie", ""))

    def test_health_audit_flags_and_persistent_session_secret(self):
        with urllib.request.urlopen(self.url + "/api/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            health = json.load(resp)
            self.assertTrue(health["ok"])
            self.assertTrue(health["requireAttestation"])
            self.assertTrue(health["ledgerBalanced"])

        self.http.renters["other"] = "other-password"
        student_state = self.req("/api/state")
        other_state = self.req("/api/state", account="other:other-password")
        self.assertTrue(student_state["isAuditViewer"])
        self.assertTrue(student_state["requireAttestation"])
        self.assertFalse(other_state["isAuditViewer"])
        self.assertEqual(other_state["securityEvents"], [])

        # Login before server restart, then verify cookie still works on a new server pointing to same DB
        login_req = urllib.request.Request(
            self.url + "/api/login",
            data=json.dumps({"username": "student", "password": "test-password"}).encode(),
            headers={"Content-Type": "application/json", "X-InterCompute-UI": "1"},
        )
        with urllib.request.urlopen(login_req, timeout=5) as resp:
            cookie_pair = resp.headers.get("Set-Cookie", "").split(";", 1)[0]

        http2 = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        http2.renters = {"student": "test-password"}
        http2.tokens = {"laptop-a": "token-a"}
        thread2 = threading.Thread(target=http2.serve_forever)
        thread2.start()
        self.addCleanup(thread2.join)
        self.addCleanup(http2.server_close)
        self.addCleanup(http2.shutdown)
        url2 = f"http://127.0.0.1:{http2.server_port}"

        authed_req = urllib.request.Request(url2 + "/api/state", headers={"Cookie": cookie_pair})
        with urllib.request.urlopen(authed_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.load(resp)["user"], "student")


class SecurityUnitTest(unittest.TestCase):
    def test_rate_limiter_pruning_and_window_reset(self):
        limiter = security.RateLimiter(window=10, limit=2)
        self.assertFalse(limiter.is_blocked("unknown-ip", now=100))
        self.assertNotIn("unknown-ip", limiter._events)

        self.assertTrue(limiter.record_and_check("ip-1", now=100))
        self.assertTrue(limiter.record_and_check("ip-1", now=101))
        self.assertFalse(limiter.record_and_check("ip-1", now=102))
        self.assertTrue(limiter.is_blocked("ip-1", now=105))

        # After the window elapses, checking another key prunes expired buckets
        self.assertTrue(limiter.record_and_check("ip-2", now=115))
        self.assertNotIn("ip-1", limiter._events)
        self.assertFalse(limiter.is_blocked("ip-1", now=115))
        self.assertTrue(limiter.record_and_check("ip-1", now=116))

        # Non-positive window is a no-op
        disabled = security.RateLimiter(window=0, limit=1)
        self.assertTrue(disabled.record_and_check("ip-3", now=100))
        self.assertFalse(disabled.is_blocked("ip-3", now=100))
        self.assertEqual(disabled._events, {})

    def test_verify_evidence_timestamp_and_payload_edge_cases(self):
        digests = {"train.py": "a" * 64}
        now = 1000.0
        base = {
            "worker": "w1",
            "nonce": "n1",
            "gpu": "RTX",
            "mode": "container",
            "services": ["training"],
            "digests": digests,
            "timestamp": now,
        }
        base["signature"] = security.sign_evidence("tok", base)
        ok, _, _ = security.verify_evidence("tok", base, "n1", digests, now=now)
        self.assertTrue(ok)

        # Non-dict payloads
        for bad_payload in (None, [], "evidence", 123):
            ok, reason, _ = security.verify_evidence("tok", bad_payload, "n1", digests, now=now)
            self.assertFalse(ok)
            self.assertIn("Missing attestation", reason)

        # Expired and far-future timestamps
        for bad_ts in (now - security.NONCE_TTL_SECONDS - 1, now + security.NONCE_TTL_SECONDS + 1, "1000", True):
            tampered = dict(base, timestamp=bad_ts)
            tampered["signature"] = security.sign_evidence("tok", tampered)
            ok, reason, _ = security.verify_evidence("tok", tampered, "n1", digests, now=now)
            self.assertFalse(ok)
            self.assertIn("freshness", reason)

    def test_log_security_event_deduped_and_retention(self):
        with tempfile.TemporaryDirectory() as directory:
            original_db = server.DB
            try:
                server.DB = Path(directory) / "dedup.sqlite"
                with server.transaction() as db:
                    db.executescript(server.SCHEMA)
                    self.assertTrue(
                        security.log_security_event_deduped(
                            db, "attestation_verified", "w1", "RATS abc", min_interval=60, now=100
                        )
                    )
                    # Suppressed within min_interval
                    self.assertFalse(
                        security.log_security_event_deduped(
                            db, "attestation_verified", "w1", "RATS abc", min_interval=60, now=130
                        )
                    )
                    # Different actor still logs
                    self.assertTrue(
                        security.log_security_event_deduped(
                            db, "attestation_verified", "w2", "RATS abc", min_interval=60, now=130
                        )
                    )
                    # Allowed again once min_interval has elapsed
                    self.assertTrue(
                        security.log_security_event_deduped(
                            db, "attestation_verified", "w1", "RATS abc", min_interval=60, now=160
                        )
                    )
                    count = db.execute("SELECT COUNT(*) FROM security_events").fetchone()[0]
                    self.assertEqual(count, 3)

                    # Retention cap keeps latest max_rows
                    for idx in range(5):
                        security.log_security_event(
                            db, "test_event", f"w{idx}", f"detail-{idx}", now=200 + idx, max_rows=4
                        )
                    rows = db.execute("SELECT detail FROM security_events ORDER BY id ASC").fetchall()
                    self.assertEqual([r[0] for r in rows], ["detail-1", "detail-2", "detail-3", "detail-4"])
            finally:
                server.DB = original_db

    def test_validators_and_security_headers(self):
        self.assertEqual(security.validate_hex_id("DeadBeef"), "deadbeef")
        self.assertEqual(security.validate_hex_id("0123456789abcdef" * 2), "0123456789abcdef" * 2)
        for bad_hex in (None, 12345678, "", "abc", "a" * 33, "deadbee!", "../etc/passwd", "dead beef"):
            self.assertIsNone(security.validate_hex_id(bad_hex))

        self.assertEqual(security.validate_positive_int(42), 42)
        self.assertEqual(security.validate_positive_int("42"), 42)
        for bad_int in (None, True, False, 0, -1, "0", "-5", "1.5", " 42", "42;drop", "²"):
            self.assertIsNone(security.validate_positive_int(bad_int))

        for header in ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
            self.assertIn(header, security.SECURITY_HEADERS)

    def test_validate_public_coordinator_url_rejects_local_and_http(self):
        self.assertEqual(
            security.validate_public_coordinator_url("https://demo.trycloudflare.com/"),
            "https://demo.trycloudflare.com",
        )
        self.assertEqual(
            security.validate_public_coordinator_url("https://1.1.1.1:8443"),
            "https://1.1.1.1:8443",
        )
        for bad in (
            "http://example.com",
            "http://127.0.0.1:8000",
            "https://127.0.0.1:8000",
            "https://localhost:8000",
            "https://192.168.1.50:8000",
            "https://10.0.0.5:8000",
            "https://172.16.0.10:8000",
            "https://mybox.local",
            "https://internal-host",
            "https://example.com/api",
        ):
            with self.assertRaises(ValueError, msg=bad):
                security.validate_public_coordinator_url(bad)

    def test_public_only_mode_blocks_local_http_and_allows_forwarded_https(self):
        with tempfile.TemporaryDirectory() as directory:
            original_db = server.DB
            try:
                server.DB = Path(directory) / "pub.sqlite"
                with server.transaction() as db:
                    db.executescript(server.SCHEMA)
                http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
                http.renters = {"student": "test-password"}
                http.tokens = {"laptop-a": "token-a"}
                http.public_only = True
                thread = threading.Thread(target=http.serve_forever)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{http.server_port}"
                    with urllib.request.urlopen(base + "/api/health", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                    with self.assertRaises(urllib.error.HTTPError) as local_err:
                        urllib.request.urlopen(base + "/", timeout=5)
                    self.assertEqual(local_err.exception.code, 403)
                    req = urllib.request.Request(
                        base + "/",
                        headers={"Host": "demo.trycloudflare.com", "X-Forwarded-Proto": "https"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                finally:
                    http.shutdown()
                    http.server_close()
                    thread.join()
            finally:
                server.DB = original_db


if __name__ == "__main__":
    unittest.main()
