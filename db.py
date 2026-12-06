from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

LEASE_SECONDS = 20
STARTING_CREDITS = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, created REAL NOT NULL, deadline REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'training', owner TEXT NOT NULL DEFAULT 'student',
    input_name TEXT, input_data BLOB, model TEXT
);
CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY, gpu TEXT NOT NULL, mode TEXT NOT NULL, seen REAL NOT NULL,
    available INTEGER NOT NULL, services TEXT NOT NULL DEFAULT '["training"]',
    attested INTEGER NOT NULL DEFAULT 0, attestation_digest TEXT,
    uplink_mbps REAL NOT NULL DEFAULT 10.0, churn_events INTEGER NOT NULL DEFAULT 0,
    total_claims INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS trials (
    id INTEGER PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id),
    rate REAL NOT NULL, epochs INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
    worker TEXT REFERENCES workers(id), assignment TEXT, lease REAL,
    attempts INTEGER NOT NULL DEFAULT 0, accuracy REAL, seconds REAL, gpu TEXT, error TEXT,
    frame INTEGER, interrupted_at REAL, recovery_seconds REAL,
    checkpoint_epoch INTEGER NOT NULL DEFAULT 0, checkpoint_data BLOB,
    resumed_from_epoch INTEGER NOT NULL DEFAULT 0,
    placement_cost REAL
);
CREATE TABLE IF NOT EXISTS credits (
    trial INTEGER PRIMARY KEY REFERENCES trials(id), worker TEXT NOT NULL REFERENCES workers(id),
    amount INTEGER NOT NULL, settled REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS trials_status ON trials(status, id);
CREATE TABLE IF NOT EXISTS rendered_frames (
    trial INTEGER PRIMARY KEY REFERENCES trials(id), png BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS trained_models (
    trial INTEGER PRIMARY KEY REFERENCES trials(id), data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS security_events (
    id INTEGER PRIMARY KEY, created REAL NOT NULL, event_type TEXT NOT NULL,
    actor TEXT NOT NULL, severity TEXT NOT NULL, detail TEXT NOT NULL
);
"""

MIGRATIONS = (
    ("jobs", "input_name", "TEXT"),
    ("jobs", "input_data", "BLOB"),
    ("jobs", "model", "TEXT"),
    ("jobs", "owner", "TEXT NOT NULL DEFAULT 'student'"),
    ("jobs", "kind", "TEXT NOT NULL DEFAULT 'training'"),
    ("workers", "services", """TEXT NOT NULL DEFAULT '["training"]'"""),
    ("workers", "attested", "INTEGER NOT NULL DEFAULT 0"),
    ("workers", "attestation_digest", "TEXT"),
    ("workers", "uplink_mbps", "REAL NOT NULL DEFAULT 10.0"),
    ("workers", "churn_events", "INTEGER NOT NULL DEFAULT 0"),
    ("workers", "total_claims", "INTEGER NOT NULL DEFAULT 0"),
    ("trials", "frame", "INTEGER"),
    ("trials", "interrupted_at", "REAL"),
    ("trials", "recovery_seconds", "REAL"),
    ("trials", "checkpoint_epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("trials", "checkpoint_data", "BLOB"),
    ("trials", "resumed_from_epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("trials", "placement_cost", "REAL"),
)


def _configure_connection(db, *, read_only=False):
    db.row_factory = sqlite3.Row
    if not read_only:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = NORMAL")
    db.execute("PRAGMA temp_store = MEMORY")
    db.execute("PRAGMA cache_size = -16000")
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 5000")
    if read_only:
        db.execute("PRAGMA query_only = ON")
    return db


def connect(db_path):
    """Open a configured SQLite connection with WAL mode and safe performance pragmas."""
    db = sqlite3.connect(db_path, timeout=10)
    return _configure_connection(db, read_only=False)


def initialize(db_path):
    """Create the database schema and apply idempotent column migrations."""
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(db_path)) as db, db:
        db.executescript(SCHEMA)
        for table, column, definition in MIGRATIONS:
            columns = {entry[1] for entry in db.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


@contextmanager
def transaction(db_path):
    """Run a write transaction using BEGIN IMMEDIATE."""
    with closing(connect(db_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


@contextmanager
def read_only(db_path):
    """Open a non-blocking read-only snapshot connection."""
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        _configure_connection(db, read_only=True)
        yield db


def expire(db, now):
    """Expire past-deadline jobs and timed-out worker leases, failing trials after 3 attempts."""
    db.execute("""
        UPDATE trials SET status='expired', assignment=NULL, lease=NULL
        WHERE status IN ('queued','running') AND job IN (SELECT id FROM jobs WHERE deadline <= ?)
    """, (now,))
    expired_workers = db.execute(
        "SELECT worker FROM trials WHERE status='running' AND lease <= ? AND worker IS NOT NULL", (now,)
    ).fetchall()
    for row in expired_workers:
        db.execute("UPDATE workers SET churn_events=churn_events+1 WHERE id=?", (row["worker"],))
    db.execute("""
        UPDATE trials SET status=CASE WHEN attempts >= 3 THEN 'failed' ELSE 'queued' END,
            error='Worker lease expired', interrupted_at=lease, assignment=NULL, lease=NULL
        WHERE status='running' AND lease <= ?
    """, (now,))
    discard_finished_uploads(db)


def discard_finished_uploads(db):
    db.execute("""
        UPDATE jobs SET input_data=NULL WHERE input_data IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM trials WHERE job=jobs.id AND status IN ('queued','running'))
    """)


def balances(db, owner):
    """Return available, reserved, and spent credit counts for an owner."""
    paid = db.execute("""
        SELECT COALESCE(SUM(amount),0) FROM credits
        JOIN trials ON trials.id=credits.trial JOIN jobs ON jobs.id=trials.job WHERE owner=?
    """, (owner,)).fetchone()[0]
    reserved = db.execute("""
        SELECT COUNT(*) FROM trials JOIN jobs ON jobs.id=trials.job
        WHERE owner=? AND status IN ('queued','running')
    """, (owner,)).fetchone()[0]
    return {"available": STARTING_CREDITS - paid - reserved, "reserved": reserved, "spent": paid}


def verify_all_ledgers(db):
    """Verify available + reserved + spent == STARTING_CREDITS for every job owner."""
    owners = [row[0] for row in db.execute("SELECT DISTINCT owner FROM jobs").fetchall()]
    for owner in owners:
        summary = balances(db, owner)
        if summary["available"] + summary["reserved"] + summary["spent"] != STARTING_CREDITS:
            return False
    return True
