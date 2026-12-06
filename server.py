"""Single-coordinator API for an invited InterCompute pilot."""
import base64
import binascii
import hmac
import io
import json
import os
import secrets
import sqlite3
import struct
import time
import uuid
import zipfile
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import db as store
import scheduler
import security
from train import read_tabular

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("INTERCOMPUTE_DB", "data/intercompute.sqlite"))
LEASE_SECONDS = store.LEASE_SECONDS
STARTING_CREDITS = store.STARTING_CREDITS
LEARNING_RATES = (0.0001, 0.0003, 0.001, 0.003, 0.01, 0.03)
SERVICES = ("training", "blender", "training-upload", "blender-upload")
MAX_SCENE_SIZE = 2 * 1024 * 1024
MAX_CSV_SIZE = 256 * 1024
MAX_MODEL_SIZE = 64 * 1024
MAX_RENDER_FRAMES = 24
MAX_PNG_SIZE = 1024 * 1024
MAX_CHECKPOINT_SIZE = 12 * 1024 * 1024
SCHEMA = store.SCHEMA


@contextmanager
def transaction():
    with store.transaction(DB) as conn:
        yield conn


@contextmanager
def read_only():
    with store.read_only(DB) as conn:
        yield conn


def expire(db, now):
    store.expire(db, now)


def balances(db, owner):
    return store.balances(db, owner)


def snapshot(db, now, owner, audit_renter="student", require_attestation=False):
    jobs = [dict(row) for row in db.execute(
        "SELECT id,created,deadline,kind,owner,input_name,model FROM jobs WHERE owner=? ORDER BY created DESC", (owner,))]
    trials = db.execute("""
        SELECT trials.id,job,rate,epochs,status,worker,attempts,accuracy,seconds,gpu,error,frame,
            recovery_seconds,checkpoint_epoch,resumed_from_epoch,placement_cost,
            EXISTS (SELECT 1 FROM trained_models WHERE trial=trials.id) AS model_ready
        FROM trials JOIN jobs ON jobs.id=trials.job WHERE owner=? ORDER BY trials.id
    """, (owner,))
    by_job = {job["id"]: [] for job in jobs}
    for trial in trials:
        by_job[trial["job"]].append(dict(trial))
    for job in jobs:
        job["trials"] = by_job[job["id"]]
    workers = [
        dict(row) for row in db.execute("""
            SELECT workers.*, seen > ? AS online,
                EXISTS(SELECT 1 FROM trials WHERE worker=workers.id AND status='running') AS busy,
                COALESCE((SELECT SUM(amount) FROM credits WHERE worker=workers.id AND trial IN (
                    SELECT trials.id FROM trials JOIN jobs ON jobs.id=trials.job WHERE owner=?
                )),0) AS earned,
                COALESCE((SELECT COUNT(*) FROM trials WHERE worker=workers.id AND status='complete'),0) AS completed_count,
                COALESCE((SELECT SUM(seconds) FROM trials WHERE worker=workers.id AND status='complete'),0.0) AS total_compute_seconds,
                (SELECT placement_cost FROM trials WHERE worker=workers.id AND placement_cost IS NOT NULL ORDER BY id DESC LIMIT 1) AS last_placement_cost,
                (SELECT CASE WHEN frame IS NOT NULL THEN 'Blender frame #' || frame ELSE 'ML lr=' || rate END
                    FROM trials WHERE worker=workers.id AND status='running' ORDER BY id DESC LIMIT 1) AS active_task
            FROM workers ORDER BY id
        """, (now - LEASE_SECONDS, owner))
    ]
    for worker in workers:
        worker["services"] = json.loads(worker["services"])
        worker["attested"] = bool(worker["attested"])
        claims = worker.get("total_claims") or 0
        completed_count = worker.get("completed_count") or 0
        total_secs = float(worker.get("total_compute_seconds") or 0.0)
        worker["churnRate"] = round((worker.get("churn_events") or 0) / claims, 3) if claims > 0 else 0.0
        worker["completedCount"] = completed_count
        worker["totalComputeSeconds"] = round(total_secs, 1)
        worker["avgTaskSeconds"] = round(total_secs / completed_count, 2) if completed_count > 0 else None
        worker["lastPlacementCost"] = worker.pop("last_placement_cost", None)
        worker["activeTask"] = worker.pop("active_task", None)
    is_audit_viewer = owner == audit_renter
    security_events = [
        dict(row) for row in db.execute(
            "SELECT id,created,event_type,actor,severity,detail FROM security_events ORDER BY id DESC LIMIT 12"
        )
    ] if is_audit_viewer else []
    credit_summary = balances(db, owner)
    ledger_balanced = (
        credit_summary["available"] + credit_summary["reserved"] + credit_summary["spent"] == STARTING_CREDITS
        and store.verify_all_ledgers(db)
    )
    return {
        "user": owner,
        "jobs": jobs,
        "workers": workers,
        "credits": credit_summary,
        "ledgerBalanced": ledger_balanced,
        "leaseSeconds": LEASE_SECONDS,
        "metrics": scheduler.compute_metrics(db),
        "securityEvents": security_events,
        "isAuditViewer": is_audit_viewer,
        "requireAttestation": bool(require_attestation),
    }


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, value, content_type="application/json", headers=None):
        body = json.dumps(value).encode() if content_type == "application/json" else value
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, val in security.SECURITY_HEADERS.items():
            self.send_header(key, val)
        for key, val in (headers or {}).items():
            self.send_header(key, val)
        self.end_headers()
        self.wfile.write(body)

    def _limiter(self):
        if not hasattr(self.server, "limiter"):
            self.server.limiter = security.RateLimiter()
        return self.server.limiter

    def _nonces(self):
        if not hasattr(self.server, "nonces"):
            self.server.nonces = security.NonceStore()
        return self.server.nonces

    def _digests(self):
        if not hasattr(self.server, "workload_digests"):
            self.server.workload_digests = security.expected_workload_digests()
        return self.server.workload_digests

    def _session_secret(self):
        secret = getattr(self.server, "session_secret", None)
        if secret is not None:
            return secret
        env_secret = os.environ.get("INTERCOMPUTE_SESSION_SECRET")
        if env_secret:
            secret = env_secret.encode()
        elif str(DB) != ":memory:":
            key_path = DB.parent / ".session_secret"
            try:
                if key_path.is_file():
                    raw = key_path.read_bytes().strip()
                    if len(raw) >= 32:
                        secret = raw
            except OSError:
                secret = None
            if secret is None:
                secret = secrets.token_bytes(32)
                try:
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secret)
                    os.chmod(key_path, 0o600)
                except OSError:
                    pass
        else:
            secret = secrets.token_bytes(32)
        self.server.session_secret = secret
        return secret

    def _session_cookie_flags(self):
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return "; HttpOnly; SameSite=Lax; Path=/" + ("; Secure" if proto == "https" else "")

    def _audit(self, event_type, actor, detail, severity="warn"):
        try:
            with transaction() as db:
                security.log_security_event_deduped(db, event_type, actor, detail, min_interval=10, severity=severity)
        except sqlite3.Error:
            pass

    def _client_ip(self):
        peer = self.client_address[0]
        if getattr(self.server, "public_only", False) and peer in ("127.0.0.1", "::1"):
            forwarded = (
                self.headers.get("CF-Connecting-IP", "").strip()
                or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            )
            if forwarded:
                return forwarded[:64]
        return peer

    def renter(self):
        client_ip = self._client_ip()
        if self._limiter().is_blocked(client_ip):
            raise ApiError(429, "Too many failed authentication attempts")
        cookie_header = self.headers.get("Cookie", "")
        if cookie_header:
            jar = SimpleCookie()
            try:
                jar.load(cookie_header)
            except Exception:
                jar = SimpleCookie()
            morsel = jar.get("intercompute_session")
            if morsel is not None:
                user = security.verify_session_cookie(self._session_secret(), morsel.value, self.server.renters)
                if user is not None:
                    return user
        supplied = self.headers.get("Authorization", "").encode()
        for name, password in self.server.renters.items():
            expected = base64.b64encode(f"{name}:{password}".encode())
            if hmac.compare_digest(supplied, b"Basic " + expected):
                return name
        if supplied:
            self._limiter().record_and_check(client_ip)
            self._audit("auth_failed", client_ip, "Invalid renter credentials")
        raise ApiError(401, "Sign in with a configured renter account")

    def login_renter(self):
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "Use application/json")
        client_ip = self._client_ip()
        if self._limiter().is_blocked(client_ip):
            raise ApiError(429, "Too many failed authentication attempts")
        data = self.body(2048)
        username = data.get("username")
        password = data.get("password")
        if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
            raise ApiError(400, "Enter your username and password")
        matched = None
        for name, secret in self.server.renters.items():
            if hmac.compare_digest(username.encode(), name.encode()) and hmac.compare_digest(password.encode(), secret.encode()):
                matched = name
                break
        if matched is None:
            self._limiter().record_and_check(client_ip)
            self._audit("auth_failed", client_ip, f"Invalid login for {username[:32]}")
            raise ApiError(401, "Invalid username or password")
        token = security.sign_session_cookie(self._session_secret(), matched)
        cookie = f"intercompute_session={token}; Max-Age={security.SESSION_TTL_SECONDS}{self._session_cookie_flags()}"
        return self.respond(200, {"ok": True, "user": matched}, headers={"Set-Cookie": cookie})

    def logout_renter(self):
        cookie = f"intercompute_session=; Max-Age=0{self._session_cookie_flags()}"
        return self.respond(200, {"ok": True}, headers={"Set-Cookie": cookie})

    def worker(self):
        client_ip = self._client_ip()
        if self._limiter().is_blocked(f"w:{client_ip}"):
            raise ApiError(429, "Too many failed worker authentication attempts")
        supplied = self.headers.get("Authorization", "").encode()
        for worker, token in self.server.tokens.items():
            if hmac.compare_digest(supplied, f"Bearer {token}".encode()):
                return worker
        self._limiter().record_and_check(f"w:{client_ip}")
        self._audit("worker_auth_failed", client_ip, "Unknown worker bearer token")
        raise ApiError(403, "Unknown worker token")

    def body(self, maximum=4096):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= maximum:
                raise ValueError()
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, UnicodeError, RecursionError):
            raise ApiError(400, "Expected a JSON object within the request size limit") from None

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def _require_public_https(self, path):
        if not getattr(self.server, "public_only", False) or path == "/api/health":
            return
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        raw_host = self.headers.get("X-Forwarded-Host", "").split(",")[0].strip() or self.headers.get("Host", "").strip()
        try:
            hostname = urlsplit(f"//{raw_host}").hostname or ""
        except ValueError:
            hostname = ""
        if proto != "https" or not security.is_public_hostname(hostname):
            raise ApiError(403, "Public HTTPS origin required; local network access is disabled")

    def handle_request(self):
        path = urlsplit(self.path).path
        try:
            self._require_public_https(path)
            if path == "/api/worker/challenge":
                worker = self.worker()
                if self.command != "GET":
                    raise ApiError(405, "Use GET")
                result = {"nonce": self._nonces().issue(worker), "worker": worker}
            elif path.startswith("/api/worker/"):
                worker = self.worker()
                if self.command != "POST":
                    raise ApiError(405, "Use POST")
                if path == "/api/worker/finish":
                    maximum = 4 * ((MAX_PNG_SIZE + 2) // 3) + 4096
                elif path == "/api/worker/checkpoint":
                    maximum = 4 * ((MAX_CHECKPOINT_SIZE + 2) // 3) + 4096
                else:
                    maximum = 8192
                data = self.body(maximum)
                result = self.worker_action(path, worker, data)
            else:
                assets = {
                    "/": ("index.html", "text/html; charset=utf-8"),
                    "/dashboard": ("index.html", "text/html; charset=utf-8"),
                    "/home": ("home.html", "text/html; charset=utf-8"),
                    "/offline.html": ("offline.html", "text/html; charset=utf-8"),
                    "/sample-classification.csv": ("sample-classification.csv", "text/csv; charset=utf-8"),
                    "/blender-smoke.png": ("blender-smoke.png", "image/png"),
                    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
                    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                    "/style.css": ("style.css", "text/css; charset=utf-8"),
                }
                if self.command == "GET" and path in assets:
                    name, mime = assets[path]
                    return self.respond(200, (ROOT / "web" / name).read_bytes(), mime)
                if self.command == "GET" and path == "/api/health":
                    now = time.time()
                    with read_only() as db:
                        online = db.execute(
                            "SELECT COUNT(*) FROM workers WHERE seen > ?", (now - LEASE_SECONDS,)
                        ).fetchone()[0]
                        balanced = store.verify_all_ledgers(db)
                    return self.respond(200, {
                        "ok": True,
                        "workersOnline": online,
                        "requireAttestation": bool(getattr(self.server, "require_attestation", False)),
                        "ledgerBalanced": balanced,
                    })
                if self.command == "POST" and path == "/api/login":
                    return self.login_renter()
                if self.command == "POST" and path == "/api/logout":
                    return self.logout_renter()
                owner = self.renter()
                if self.command == "GET" and path.startswith("/api/models/"):
                    return self.model_download(path.removeprefix("/api/models/"), owner)
                if self.command == "GET" and path.startswith("/api/frames/"):
                    return self.frame_download(path.removeprefix("/api/frames/"), owner)
                if self.command == "GET" and path.startswith("/api/renders/"):
                    return self.render_download(path.removeprefix("/api/renders/"), owner)
                if self.command == "GET" and path == "/api/state":
                    now = time.time()
                    audit_renter = getattr(self.server, "audit_renter", "student")
                    req_att = getattr(self.server, "require_attestation", False)
                    with read_only() as db:
                        needs_expire = db.execute("""
                            SELECT 1 FROM trials JOIN jobs ON jobs.id=trials.job
                            WHERE (status IN ('queued','running') AND deadline <= ?)
                               OR (status='running' AND lease <= ?)
                            LIMIT 1
                        """, (now, now)).fetchone() is not None
                        if not needs_expire:
                            result = snapshot(db, now, owner, audit_renter, req_att)
                    if needs_expire:
                        with transaction() as db:
                            expire(db, now)
                            result = snapshot(db, now, owner, audit_renter, req_att)
                elif self.command == "POST" and path == "/api/jobs":
                    if self.headers.get_content_type() != "application/json":
                        raise ApiError(415, "Use application/json")
                    result = self.create_job(self.body(4 * ((MAX_SCENE_SIZE + 2) // 3) + 8192), owner)
                elif self.command == "POST" and path.startswith("/api/cancel/"):
                    if self.headers.get_content_type() != "application/json":
                        raise ApiError(415, "Use application/json")
                    self.body()
                    result = self.cancel_job(path.removeprefix("/api/cancel/"), owner)
                else:
                    raise ApiError(404, "Unknown endpoint")
            self.respond(200, result)
        except ApiError as error:
            send_basic_challenge = error.status == 401 and self.headers.get("X-InterCompute-UI") != "1"
            headers = {"WWW-Authenticate": 'Basic realm="InterCompute"'} if send_basic_challenge else {}
            self.respond(error.status, {"error": error.message}, headers=headers)

    def create_job(self, data, owner):
        kind = data.get("kind", "training")
        custom = data.get("input")
        name, raw, model = None, None, None
        if kind in ("blender", "training") and custom is not None:
            name, raw, model = validate_upload(kind, custom, data.get("model"))
        rates = data.get("rates")
        epochs = data.get("epochs")
        if kind == "blender":
            first, last = data.get("first"), data.get("last")
            if (type(first) is not int or type(last) is not int or not 1 <= first <= last <= (10000 if name else 60)
                    or last - first + 1 > MAX_RENDER_FRAMES):
                raise ApiError(400, "Choose up to 24 consecutive frames within the supported range")
            tasks = [(0, 0, frame) for frame in range(first, last + 1)]
        elif kind != "training":
            raise ApiError(400, "Unknown GPU service")
        elif (
            not isinstance(rates, list) or not 1 <= len(rates) <= 6
            or any(type(rate) not in (float, int) or rate not in LEARNING_RATES for rate in rates)
            or len(set(rates)) != len(rates) or type(epochs) is not int or not 1 <= epochs <= 5
        ):
            raise ApiError(400, "Choose one to six distinct preset rates and one to five epochs")
        else:
            tasks = [(rate, epochs, None) for rate in rates]
        with transaction() as db:
            now = time.time()
            expire(db, now)
            if balances(db, owner)["available"] < len(tasks):
                raise ApiError(409, "Insufficient available credits")
            job = uuid.uuid4().hex[:12]
            db.execute("""
                INSERT INTO jobs(id,created,deadline,kind,owner,input_name,input_data,model)
                VALUES (?,?,?,?,?,?,?,?)
            """, (job, now, now + 1800, kind, owner, name, raw, model))
            db.executemany("INSERT INTO trials(job,rate,epochs,frame) VALUES (?,?,?,?)",
                           [(job, *task) for task in tasks])
        return {"id": job}

    def cancel_job(self, job, owner):
        job_id = security.validate_hex_id(job, min_len=8, max_len=32)
        if job_id is None:
            raise ApiError(404, "Job not found")
        with transaction() as db:
            if db.execute("SELECT 1 FROM jobs WHERE id=? AND owner=?", (job_id, owner)).fetchone() is None:
                raise ApiError(404, "Job not found")
            expire(db, time.time())
            db.execute("""
                UPDATE trials SET status='cancelled', assignment=NULL, lease=NULL
                WHERE job=? AND status IN ('queued','running')
            """, (job_id,))
            store.discard_finished_uploads(db)
        return {"ok": True}

    def model_download(self, trial_id, owner):
        parsed_id = security.validate_positive_int(trial_id)
        if parsed_id is None:
            raise ApiError(404, "Model is not ready")
        with read_only() as db:
            row = db.execute("""
                SELECT data FROM trained_models JOIN trials ON trials.id=trained_models.trial
                JOIN jobs ON jobs.id=trials.job WHERE trial=? AND owner=?
            """, (parsed_id, owner)).fetchone()
        if row is None:
            raise ApiError(404, "Model is not ready")
        self.respond(200, row["data"], "application/octet-stream", {
            "Content-Disposition": f'attachment; filename="intercompute-model-{parsed_id}.json"',
        })

    def frame_download(self, trial_id, owner):
        parsed_id = security.validate_positive_int(trial_id)
        if parsed_id is None:
            raise ApiError(404, "Frame is not ready")
        with read_only() as db:
            row = db.execute("""
                SELECT png FROM rendered_frames JOIN trials ON trials.id=rendered_frames.trial
                JOIN jobs ON jobs.id=trials.job WHERE trial=? AND owner=?
            """, (parsed_id, owner)).fetchone()
        if row is None:
            raise ApiError(404, "Frame is not ready")
        self.respond(200, row["png"], "image/png")

    def render_download(self, job, owner):
        job_id = security.validate_hex_id(job, min_len=8, max_len=32)
        if job_id is None:
            raise ApiError(404, "No frames are ready")
        with read_only() as db:
            frames = db.execute("""
                SELECT frame,png FROM rendered_frames JOIN trials ON trials.id=rendered_frames.trial
                JOIN jobs ON jobs.id=trials.job WHERE job=? AND owner=? ORDER BY frame
            """, (job_id, owner)).fetchall()
        if not frames:
            raise ApiError(404, "No frames are ready")
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as output:
            for row in frames:
                output.writestr(f"frame-{row['frame']:04d}.png", row["png"])
        self.respond(200, archive.getvalue(), "application/zip", {
            "Content-Disposition": f'attachment; filename="intercompute-{job_id}.zip"',
        })

    def worker_action(self, path, worker, data):
        action = path.removeprefix("/api/worker/")
        with transaction() as db:
            now = time.time()
            expire(db, now)
            if action in ("claim", "pause"):
                gpu = data.get("gpu")
                mode = data.get("mode")
                services = data.get("services", ["training"])
                uplink_mbps = data.get("uplink_mbps", 10.0)
                if (not isinstance(gpu, str) or not 1 <= len(gpu) <= 120 or mode not in ("container", "native")
                        or not isinstance(services, list) or not 1 <= len(services) <= len(SERVICES)
                        or any(service not in SERVICES for service in services)
                        or (mode != "container" and "blender-upload" in services)
                        or type(uplink_mbps) not in (int, float) or not 0.1 <= uplink_mbps <= 10000):
                    raise ApiError(400, "Invalid worker capabilities")
                attestation = data.get("attestation")
                require_attestation = getattr(self.server, "require_attestation", False)
                attested = 0
                attestation_digest = None
                if attestation is not None:
                    nonce = attestation.get("nonce") if isinstance(attestation, dict) else None
                    expected_nonce = self._nonces().consume(worker, nonce)
                    ok, reason, digest = security.verify_evidence(
                        self.server.tokens[worker], attestation, expected_nonce, self._digests(), now=now,
                        expected_claims={"worker": worker, "gpu": gpu, "mode": mode, "services": services},
                    )
                    if not ok:
                        security.log_security_event(db, "attestation_rejected", worker, reason, severity="high", now=now)
                        raise ApiError(403, reason)
                    attested = 1
                    attestation_digest = digest
                    security.log_security_event_deduped(
                        db, "attestation_verified", worker, "RATS workload & hardware verified", min_interval=60, severity="info", now=now
                    )
                elif require_attestation and action == "claim":
                    security.log_security_event_deduped(
                        db, "attestation_missing", worker, "Rejected unattested claim", min_interval=30, severity="high", now=now
                    )
                    raise ApiError(403, "RATS attestation evidence required")
                db.execute("""
                    INSERT INTO workers(id,gpu,mode,seen,available,services,attested,attestation_digest,uplink_mbps)
                    VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET gpu=excluded.gpu, mode=excluded.mode,
                        seen=excluded.seen, available=excluded.available, services=excluded.services,
                        attested=CASE WHEN excluded.attested=1 THEN 1 ELSE workers.attested END,
                        attestation_digest=COALESCE(excluded.attestation_digest, workers.attestation_digest),
                        uplink_mbps=excluded.uplink_mbps
                """, (worker, gpu, mode, now, action == "claim", json.dumps(services), attested, attestation_digest, float(uplink_mbps)))
                if action == "pause":
                    return {"ok": True}
                if db.execute("SELECT 1 FROM trials WHERE worker=? AND status='running'", (worker,)).fetchone():
                    return {"trial": None}
                trial, score = scheduler.select_trial(db, worker, services)
                if trial is None:
                    return {"trial": None}
                token = uuid.uuid4().hex
                resumed_epoch = trial["checkpoint_epoch"] or 0
                db.execute("UPDATE workers SET total_claims=total_claims+1 WHERE id=?", (worker,))
                db.execute("""
                    UPDATE trials SET status='running', worker=?, assignment=?, lease=?, attempts=attempts+1,
                        gpu=?, error=NULL, resumed_from_epoch=?, placement_cost=?,
                        recovery_seconds=COALESCE(? - interrupted_at,recovery_seconds), interrupted_at=NULL WHERE id=?
                """, (worker, token, now + LEASE_SECONDS, gpu, resumed_epoch, score, now, trial["id"]))
                payload = {
                    "id": trial["id"], "rate": trial["rate"], "epochs": trial["epochs"],
                    "frame": trial["frame"], "kind": trial["kind"],
                    "assignment": token, "placement_cost": score,
                }
                if trial["input_name"] is not None:
                    payload.update(custom=True, model=trial["model"])
                if resumed_epoch > 0:
                    checkpoint = db.execute("SELECT checkpoint_data FROM trials WHERE id=?", (trial["id"],)).fetchone()[0]
                    if checkpoint:
                        payload["checkpoint_epoch"] = resumed_epoch
                        payload["checkpoint_b64"] = base64.b64encode(checkpoint).decode("ascii")
                return {"trial": payload}
            if action not in ("heartbeat", "finish", "fail", "release", "checkpoint", "input"):
                raise ApiError(404, "Unknown worker action")
            trial_id, token = data.get("id"), data.get("assignment")
            if type(trial_id) is not int or not isinstance(token, str):
                raise ApiError(400, "Invalid assignment")
            trial = db.execute("SELECT * FROM trials WHERE id=? AND worker=? AND assignment=?",
                               (trial_id, worker, token)).fetchone()
            if trial and trial["status"] == "complete" and action == "finish":
                return {"ok": True}
            if trial is None or trial["status"] != "running":
                raise ApiError(409, "Assignment expired or was reassigned")
            db.execute("UPDATE workers SET seen=? WHERE id=?", (now, worker))
            if action == "input":
                raw = db.execute("SELECT input_data FROM jobs WHERE id=?", (trial["job"],)).fetchone()[0]
                if raw is None:
                    raise ApiError(404, "Job has no upload")
                db.execute("UPDATE trials SET lease=? WHERE id=?", (now + LEASE_SECONDS, trial_id))
                return {"data": base64.b64encode(raw).decode("ascii")}
            if action == "heartbeat":
                db.execute("UPDATE trials SET lease=? WHERE id=?", (now + LEASE_SECONDS, trial_id))
            elif action == "checkpoint":
                epoch = data.get("epoch")
                encoded = data.get("checkpoint_b64")
                if type(epoch) is not int or not 1 <= epoch <= trial["epochs"] or not isinstance(encoded, str):
                    raise ApiError(400, "Invalid checkpoint payload")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (TypeError, ValueError, binascii.Error):
                    raise ApiError(400, "Invalid checkpoint encoding") from None
                if not 0 < len(raw) <= MAX_CHECKPOINT_SIZE:
                    raise ApiError(400, "Checkpoint exceeds size limit")
                db.execute("UPDATE trials SET checkpoint_epoch=?, checkpoint_data=?, lease=? WHERE id=?",
                           (epoch, raw, now + LEASE_SECONDS, trial_id))
            elif action == "finish":
                accuracy, seconds = data.get("accuracy"), data.get("seconds")
                if type(seconds) not in (int, float) or not 0 < seconds <= 1800:
                    raise ApiError(400, "Invalid runtime")
                if trial["frame"] is not None:
                    png = decode_frame(data.get("png"))
                    db.execute("INSERT INTO rendered_frames VALUES (?,?)", (trial_id, png))
                    accuracy = None
                elif type(accuracy) not in (int, float) or not 0 <= accuracy <= 1:
                    raise ApiError(400, "Invalid training accuracy")
                if trial["frame"] is None:
                    model = db.execute("SELECT model FROM jobs WHERE id=?", (trial["job"],)).fetchone()[0]
                    if model:
                        artifact = data.get("model")
                        if not isinstance(artifact, dict) or artifact.get("architecture") != model:
                            raise ApiError(400, "Missing classifier result")
                        try:
                            encoded = json.dumps(artifact, allow_nan=False).encode()
                        except (ValueError, TypeError, RecursionError):
                            raise ApiError(400, "Invalid classifier result") from None
                        if len(encoded) > MAX_MODEL_SIZE:
                            raise ApiError(400, "Classifier result exceeds the size limit")
                        db.execute("INSERT INTO trained_models VALUES (?,?)", (trial_id, encoded))
                uplink = data.get("uplink_mbps")
                if type(uplink) in (int, float) and 0.1 <= uplink <= 10000:
                    db.execute("UPDATE workers SET uplink_mbps=? WHERE id=?", (float(uplink), worker))
                db.execute("UPDATE trials SET status='complete',accuracy=?,seconds=?,lease=NULL,checkpoint_data=NULL WHERE id=?",
                           (accuracy, seconds, trial_id))
                db.execute("INSERT INTO credits VALUES (?,?,1,?)", (trial_id, worker, now))
            else:
                error = str(data.get("error", ""))[:240] if action == "fail" else "Owner reclaimed GPU"
                status = "failed" if trial["attempts"] >= 3 else "queued"
                db.execute("UPDATE workers SET churn_events=churn_events+1 WHERE id=?", (worker,))
                db.execute("""
                    UPDATE trials SET status=?, error=?, assignment=NULL, lease=NULL WHERE id=?
                """, (status, error, trial_id))
            if action in ("finish", "fail", "release"):
                store.discard_finished_uploads(db)
            return {"ok": True}


def validate_upload(kind, data, model):
    if not isinstance(data, dict) or not isinstance(data.get("name"), str):
        raise ApiError(400, "Choose an input file")
    name = data["name"]
    if not 1 <= len(name) <= 120 or any(c in "/\\" or not c.isprintable() for c in name):
        raise ApiError(400, "Invalid input file name")
    try:
        raw = base64.b64decode(data.get("data"), validate=True)
    except (TypeError, ValueError, binascii.Error):
        raise ApiError(400, "Invalid file encoding") from None
    if kind == "blender":
        if not name.lower().endswith(".blend") or not raw.startswith(b"BLENDER") or len(raw) > MAX_SCENE_SIZE:
            raise ApiError(400, "Choose an uncompressed .blend file up to 2 MiB")
        return name, raw, None
    if model not in ("linear", "mlp") or not name.lower().endswith(".csv") or len(raw) > MAX_CSV_SIZE:
        raise ApiError(400, "Choose a classifier and a CSV file up to 256 KiB")
    try:
        read_tabular(raw)
    except ValueError as error:
        raise ApiError(400, str(error)) from None
    return name, raw, model


def decode_frame(encoded):
    try:
        png = base64.b64decode(encoded, validate=True)
        if (not 45 <= len(png) <= MAX_PNG_SIZE
                or not png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                or struct.unpack_from(">II", png, 16) != (640, 360)):
            raise ValueError()
        offset = 8
        has_pixels = False
        while offset + 12 <= len(png):
            size, kind = struct.unpack_from(">I4s", png, offset)
            end = offset + 12 + size
            if end > len(png) or binascii.crc32(png[offset + 4:end - 4]) != int.from_bytes(png[end - 4:end], "big"):
                break
            if kind == b"IDAT" and size:
                has_pixels = True
            if kind == b"IEND":
                if size == 0 and end == len(png) and has_pixels:
                    return png
                break
            offset = end
        raise ValueError()
    except (TypeError, ValueError, binascii.Error):
        raise ApiError(400, "Expected a PNG frame up to 1 MiB") from None


def main():
    password = os.environ.get("INTERCOMPUTE_PASSWORD")
    tokens = json.loads(os.environ.get("INTERCOMPUTE_WORKERS", "{}"))
    renters = json.loads(os.environ.get("INTERCOMPUTE_RENTERS", "{}"))
    if not isinstance(renters, dict):
        raise SystemExit("INTERCOMPUTE_RENTERS must be a JSON object")
    if password:
        renters.setdefault("student", password)
    if (not renters or any(not name or ":" in name or not isinstance(secret, str) or not secret
                           for name, secret in renters.items())):
        raise SystemExit("Configure INTERCOMPUTE_RENTERS or INTERCOMPUTE_PASSWORD")
    if (not isinstance(tokens, dict) or not tokens
            or any(not name or not isinstance(token, str) or not token for name, token in tokens.items())
            or len(set(tokens.values())) != len(tokens)):
        raise SystemExit("Set INTERCOMPUTE_WORKERS (JSON worker names to distinct tokens).")
    store.initialize(DB)
    bind = os.environ.get("INTERCOMPUTE_BIND", "127.0.0.1")
    port = int(os.environ.get("INTERCOMPUTE_PORT", "8000"))
    with ThreadingHTTPServer((bind, port), Handler) as server:
        server.renters = renters
        server.tokens = tokens
        server.audit_renter = os.environ.get("INTERCOMPUTE_AUDIT_RENTER", "student")
        server.require_attestation = os.environ.get("INTERCOMPUTE_REQUIRE_ATTESTATION") == "1"
        server.public_only = os.environ.get("INTERCOMPUTE_ALLOW_LOCAL") != "1"
        print(f"InterCompute at http://{bind}:{port} (public_only={server.public_only})", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
