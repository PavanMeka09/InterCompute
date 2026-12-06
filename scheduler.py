"""Upload-aware, risk-adjusted scheduling J(i, k) and GhostInTheMachine metrics."""


def worker_profile(db, worker_id):
    """Return clamped uplink_mbps and Laplace-smoothed churn_rate for a worker."""
    row = db.execute(
        "SELECT uplink_mbps, churn_events, total_claims FROM workers WHERE id=?",
        (worker_id,),
    ).fetchone()
    if row is None:
        return {"uplink_mbps": 10.0, "churn_rate": 0.0}
    claims = max(row["total_claims"] or 0, 0)
    churn_events = max(row["churn_events"] or 0, 0)
    churn = churn_events / (claims + 1)
    raw_uplink = row["uplink_mbps"]
    uplink = float(raw_uplink) if raw_uplink is not None and raw_uplink > 0 else 10.0
    return {
        "uplink_mbps": min(max(uplink, 0.5), 10000.0),
        "churn_rate": min(max(churn, 0.0), 1.0),
    }


def placement_cost(trial, profile):
    """Compute GhostInTheMachine risk-adjusted placement cost J(i, k).

    Lower J(i, k) is preferred: combines estimated compute time, residential
    uplink transfer cost (D_k >> U_k), and expected restart penalty under churn.
    """
    is_blender = trial["kind"] == "blender"
    epochs = max(trial["epochs"] or 1, 1)
    ckpt_epoch = max(trial["checkpoint_epoch"] or 0, 0)
    remaining_epochs = max(epochs - ckpt_epoch, 1)
    est_compute = 3.0 if is_blender else remaining_epochs * 4.0
    payload_mb = 0.35 if is_blender else 0.05 * remaining_epochs
    uplink = min(max(float(profile.get("uplink_mbps") or 10.0), 0.5), 10000.0)
    churn_rate = min(max(float(profile.get("churn_rate") or 0.0), 0.0), 1.0)
    transfer_cost = (payload_mb * 8.0) / uplink
    restart_penalty = churn_rate * est_compute * 2.0
    return round(est_compute + transfer_cost + restart_penalty, 4)


def select_trial(db, worker_id, services):
    """Select the queued trial with minimum risk-adjusted cost J(i, k)."""
    if not services:
        return None, None
    placeholders = ",".join("?" for _ in services)
    candidates = db.execute(
        f"""
        SELECT trials.id, rate, epochs, frame, kind, checkpoint_epoch, input_name, model
        FROM trials JOIN jobs ON jobs.id = trials.job
        WHERE status = 'queued' AND
            (CASE WHEN input_name IS NULL THEN kind ELSE kind || '-upload' END) IN ({placeholders})
        ORDER BY trials.id
        LIMIT 50
        """,
        tuple(services),
    ).fetchall()
    if not candidates:
        return None, None
    profile = worker_profile(db, worker_id)
    best_trial = None
    best_key = None
    best_score = None
    for candidate in candidates:
        score = placement_cost(candidate, profile)
        ckpt = max(candidate["checkpoint_epoch"] or 0, 0)
        key = (score, -ckpt, candidate["id"])
        if best_key is None or key < best_key:
            best_key = key
            best_score = score
            best_trial = candidate
    return best_trial, best_score


def compute_metrics(db):
    """Compute Goodput-to-Overhead Ratio (GOR), recovery latency, and cluster stats."""
    rows = db.execute(
        "SELECT status, attempts, seconds, recovery_seconds, checkpoint_epoch, "
        "resumed_from_epoch, placement_cost FROM trials "
        "WHERE status IN ('complete', 'failed', 'cancelled', 'expired', 'running', 'queued')"
    ).fetchall()
    completed = [r for r in rows if r["status"] == "complete"]
    goodput = sum((r["seconds"] or 0.0) for r in completed)
    wasted_attempts = sum(
        max((r["attempts"] or 0) - (1 if r["status"] == "complete" else 0), 0)
        for r in rows
    )
    overhead = wasted_attempts * 2.0
    total_work = goodput + overhead
    gor = round((goodput / total_work) * 100.0, 2) if total_work > 0 else None
    recoveries = [r["recovery_seconds"] for r in rows if r["recovery_seconds"] is not None]
    mean_recovery = round(sum(recoveries) / len(recoveries), 2) if recoveries else None
    runtimes = [r["seconds"] for r in completed if r["seconds"] is not None]
    avg_task_seconds = round(sum(runtimes) / len(runtimes), 2) if runtimes else None
    costs = [r["placement_cost"] for r in rows if r["placement_cost"] is not None]
    mean_cost = round(sum(costs) / len(costs), 2) if costs else None
    checkpoints_saved = sum(
        1 for r in rows if (r["checkpoint_epoch"] or 0) > 0 or (r["resumed_from_epoch"] or 0) > 0
    )
    resumed_count = sum(1 for r in rows if (r["resumed_from_epoch"] or 0) > 0)
    uplink_rows = db.execute("SELECT uplink_mbps FROM workers WHERE uplink_mbps IS NOT NULL").fetchall()
    avg_uplink = (
        round(sum(float(r["uplink_mbps"]) for r in uplink_rows) / len(uplink_rows), 1)
        if uplink_rows else None
    )
    return {
        "gor": gor,
        "meanRecoverySeconds": mean_recovery,
        "recoveredCount": len(recoveries),
        "totalCompleted": len(completed),
        "totalFailed": sum(1 for r in rows if r["status"] == "failed"),
        "totalCancelled": sum(1 for r in rows if r["status"] == "cancelled"),
        "totalExpired": sum(1 for r in rows if r["status"] == "expired"),
        "totalActive": sum(1 for r in rows if r["status"] in ("queued", "running")),
        "totalComputeSeconds": round(goodput, 1),
        "avgTaskSeconds": avg_task_seconds,
        "checkpointsSaved": checkpoints_saved,
        "resumedCount": resumed_count,
        "meanPlacementCost": mean_cost,
        "avgUplinkMbps": avg_uplink,
    }
