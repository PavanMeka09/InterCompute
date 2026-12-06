"""Security, RATS-inspired attestation (RFC 9334), and rate-limiting for InterCompute."""
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
WORKLOAD_FILES = ("train.py", "render_blender.py")
NONCE_TTL_SECONDS = 120
RATE_WINDOW_SECONDS = 60
MAX_FAILURES_PER_WINDOW = 20
MAX_SECURITY_EVENTS = 500

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'",
}

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_POS_INT_RE = re.compile(r"^[0-9]+$")


def is_public_hostname(host):
    """Return True only if host is a public domain name or globally routable IP address."""
    if not isinstance(host, str) or not host:
        return False
    cleaned = host.strip().strip("[]").lower().rstrip(".")
    if not cleaned or cleaned == "localhost" or cleaned.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home", ".arpa")
    ):
        return False
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return "." in cleaned
    return addr.is_global


def validate_public_coordinator_url(raw):
    """Validate and normalize a public HTTPS coordinator origin, rejecting HTTP and local/LAN hosts."""
    msg = "Enter a public HTTPS coordinator URL (local network and HTTP URLs are disabled)."
    if not isinstance(raw, str):
        raise ValueError(msg)
    cleaned = raw.strip()
    try:
        url = urlsplit(cleaned)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or any(c.isspace() for c in cleaned)
        ):
            raise ValueError()
        _ = url.port
        if not is_public_hostname(url.hostname):
            raise ValueError()
        return f"https://{url.netloc}"
    except ValueError:
        raise ValueError(msg) from None


def validate_hex_id(value, min_len=8, max_len=32):
    """Return normalized lowercase hex ID if valid within length bounds, else None."""
    if not isinstance(value, str) or not (min_len <= len(value) <= max_len):
        return None
    if not _HEX_RE.fullmatch(value):
        return None
    return value.lower()


def validate_positive_int(value):
    """Return positive int (> 0) for integer or digit-only string inputs, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and _POS_INT_RE.fullmatch(value):
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def compute_file_sha256(path):
    """Return hex SHA-256 digest of a file, or empty string if missing."""
    target = Path(path)
    if not target.is_file():
        return ""
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def expected_workload_digests():
    """Return expected SHA-256 digests of bundled coordinator-approved workloads."""
    return {name: compute_file_sha256(ROOT / name) for name in WORKLOAD_FILES}


def canonical_evidence_bytes(evidence):
    """Serialize attestation claims deterministically for HMAC signing."""
    claims = {
        "worker": evidence.get("worker", ""),
        "nonce": evidence.get("nonce", ""),
        "gpu": evidence.get("gpu", ""),
        "mode": evidence.get("mode", ""),
        "services": evidence.get("services", []),
        "digests": evidence.get("digests", {}),
        "timestamp": evidence.get("timestamp", 0),
    }
    return json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()


def sign_evidence(token, claims):
    """Sign RATS-style worker attestation claims with the worker's shared key."""
    return hmac.new(token.encode(), canonical_evidence_bytes(claims), hashlib.sha256).hexdigest()


def verify_evidence(token, evidence, expected_nonce, expected_digests, now=None, expected_claims=None):
    """Verify RATS attestation evidence; returns (ok, reason, evidence_hash)."""
    if not isinstance(evidence, dict):
        return False, "Missing attestation evidence", ""
    now = time.time() if now is None else now
    nonce = evidence.get("nonce")
    if not isinstance(nonce, str) or not expected_nonce or not hmac.compare_digest(nonce, expected_nonce):
        return False, "Invalid or replayed attestation nonce", ""
    timestamp = evidence.get("timestamp")
    if type(timestamp) not in (int, float) or abs(now - timestamp) > NONCE_TTL_SECONDS:
        return False, "Attestation timestamp outside freshness window", ""
    if expected_claims is not None:
        for field in ("worker", "gpu", "mode", "services"):
            if field in expected_claims and evidence.get(field) != expected_claims[field]:
                return False, f"Attestation {field} does not match reported capability", ""
    digests = evidence.get("digests")
    if not isinstance(digests, dict):
        return False, "Missing workload measurement digests", ""
    for filename, expected_hash in expected_digests.items():
        if not expected_hash:
            continue
        supplied_hash = digests.get(filename)
        if not isinstance(supplied_hash, str) or not hmac.compare_digest(supplied_hash, expected_hash):
            return False, f"Workload measurement mismatch for {filename}", ""
    signature = evidence.get("signature")
    if not isinstance(signature, str):
        return False, "Missing attestation signature", ""
    expected_sig = sign_evidence(token, evidence)
    if not hmac.compare_digest(signature, expected_sig):
        return False, "Invalid attestation signature", ""
    evidence_hash = hashlib.sha256(canonical_evidence_bytes(evidence)).hexdigest()[:16]
    return True, "RATS evidence verified", evidence_hash


class NonceStore:
    """Thread-safe single-use challenge nonce store for worker attestation."""

    def __init__(self, ttl=NONCE_TTL_SECONDS):
        self._ttl = ttl
        self._lock = threading.Lock()
        self._nonces = {}

    def issue(self, worker_id):
        now = time.time()
        nonce = secrets.token_urlsafe(24)
        with self._lock:
            self._prune(now)
            self._nonces[worker_id] = (nonce, now + self._ttl)
        return nonce

    def consume(self, worker_id, nonce):
        now = time.time()
        with self._lock:
            self._prune(now)
            entry = self._nonces.pop(worker_id, None)
            if entry is None:
                return None
            stored_nonce, expires = entry
            if expires < now or not isinstance(nonce, str) or not hmac.compare_digest(stored_nonce, nonce):
                return None
            return stored_nonce

    def _prune(self, now):
        expired = [k for k, (_, exp) in self._nonces.items() if exp < now]
        for key in expired:
            del self._nonces[key]


class RateLimiter:
    """Sliding-window rate limiter keyed by client IP or principal."""

    def __init__(self, window=RATE_WINDOW_SECONDS, limit=MAX_FAILURES_PER_WINDOW):
        self._window = window
        self._limit = limit
        self._lock = threading.Lock()
        self._events = {}
        self._last_prune = None

    def _maybe_prune(self, now, cutoff):
        if self._last_prune is None:
            self._last_prune = now
            return
        if now - self._last_prune < self._window:
            return
        for key in list(self._events):
            kept = [t for t in self._events[key] if t > cutoff]
            if kept:
                self._events[key] = kept
            else:
                del self._events[key]
        self._last_prune = now

    def record_and_check(self, key, now=None):
        if self._window <= 0:
            return True
        now = time.time() if now is None else now
        cutoff = now - self._window
        with self._lock:
            self._maybe_prune(now, cutoff)
            bucket = [t for t in self._events.get(key, []) if t > cutoff]
            bucket.append(now)
            self._events[key] = bucket
            return len(bucket) <= self._limit

    def is_blocked(self, key, now=None):
        if self._window <= 0:
            return False
        now = time.time() if now is None else now
        cutoff = now - self._window
        with self._lock:
            self._maybe_prune(now, cutoff)
            bucket = [t for t in self._events.get(key, []) if t > cutoff]
            if bucket:
                self._events[key] = bucket
            else:
                self._events.pop(key, None)
            return len(bucket) >= self._limit


def log_security_event(db, event_type, actor, detail, severity="info", now=None, max_rows=MAX_SECURITY_EVENTS):
    """Persist an auditable security event inside the active database transaction."""
    db.execute(
        "INSERT INTO security_events(created, event_type, actor, severity, detail) VALUES (?,?,?,?,?)",
        (time.time() if now is None else now, event_type, str(actor)[:80], severity, str(detail)[:240]),
    )
    if max_rows and max_rows > 0:
        db.execute(
            "DELETE FROM security_events WHERE id NOT IN (SELECT id FROM security_events ORDER BY id DESC LIMIT ?)",
            (max_rows,),
        )


def log_security_event_deduped(
    db, event_type, actor, detail, min_interval=60, severity="info", now=None, max_rows=MAX_SECURITY_EVENTS
):
    """Log a security event unless an identical event was recorded within min_interval seconds."""
    ts = time.time() if now is None else now
    actor_s = str(actor)[:80]
    detail_s = str(detail)[:240]
    row = db.execute(
        "SELECT created FROM security_events WHERE event_type=? AND actor=? AND detail=? ORDER BY id DESC LIMIT 1",
        (event_type, actor_s, detail_s),
    ).fetchone()
    if row is not None and (ts - row[0]) < min_interval:
        return False
    log_security_event(db, event_type, actor_s, detail_s, severity=severity, now=ts, max_rows=max_rows)
    return True


SESSION_TTL_SECONDS = 43200


def sign_session_cookie(secret, username, ttl=SESSION_TTL_SECONDS, now=None):
    """Create an HMAC-SHA256 signed session token for browser cookie authentication."""
    ts = int(time.time() if now is None else now)
    payload = json.dumps({"u": username, "exp": ts + ttl}, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    key = secret if isinstance(secret, bytes) else str(secret).encode()
    sig = hmac.new(key, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def verify_session_cookie(secret, token, valid_users, now=None):
    """Verify a signed session token; returns username if valid and unexpired, else None."""
    if not isinstance(token, str) or "." not in token:
        return None
    encoded, supplied_sig = token.rsplit(".", 1)
    if not encoded or not supplied_sig:
        return None
    key = secret if isinstance(secret, bytes) else str(secret).encode()
    expected_sig = hmac.new(key, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied_sig, expected_sig):
        return None
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    username = data.get("u")
    exp = data.get("exp")
    ts = time.time() if now is None else now
    if not isinstance(username, str) or username not in valid_users or type(exp) is not int or exp < ts:
        return None
    return username
