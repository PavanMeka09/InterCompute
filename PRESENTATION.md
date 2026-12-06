# InterCompute — Full Semester Project Presentation

## 1. Project Overview
**InterCompute** is a campus volunteer GPU compute platform that pools idle student/laptop GPUs to run two real workloads:
1. **ML Parameter Sweeps** (PyTorch MNIST digit classifier and custom CSV linear/MLP classifiers across selectable learning rates & epochs, with epoch-level checkpoint resume and live SVG comparison charts).
2. **Blender 3D Rendering** (Blender 4.5.3 Cycles CUDA GPU turntable and opted-in `.blend` scene uploads, frame-level distribution, interactive turntable player, modal preview, and ZIP export).

It connects directly to our team's IEEE research paper (*GhostInTheMachine: Upload-Aware Risk-Adjusted DAG Scheduling and Incremental State-Delta Recovery for Heterogeneous Volunteer Compute Networks*) by implementing:
- **RATS-inspired Attestation Gate (IETF RFC 9334)** in `security.py`
- **Upload-Aware Risk-Adjusted Placement $J(i, k)$ & Goodput-to-Overhead Ratio (GOR)** in `scheduler.py`
- **Epoch-Level ML Checkpointing & Resume** across `train.py`, `worker.py`, and `server.py`

---

## 2. System Architecture

```mermaid
flowchart LR
    U[Student Renter Browser] -->|Session Cookie / Basic Auth + HTTPS/HTTP| S[Coordinator: server.py]
    S --> DB[(SQLite WAL: jobs, trials, credits, workers, security_events)]
    S --> SEC[security.py: RATS Verifier & Rate Limiter]
    S --> SCH[scheduler.py: J i,k Scorer & GOR]
    W[GPU Worker: worker.py] -->|1. GET /api/worker/challenge| S
    W -->|2. POST /api/worker/claim + Signed RATS Evidence| S
    W -->|3. POST /api/worker/checkpoint| S
    W -->|4. POST /api/worker/finish| S
    W -->|Sandboxed Container / Native| ML[train.py - PyTorch CUDA]
    W -->|Sandboxed Container / Native| BL[render_blender.py - Cycles CUDA]
```

---

## 3. Six-Person Workstream Breakdown

| # | Workstream | Primary Files | Implemented Deliverables |
|---|---|---|---|
| **1** | **Security (Dedicated Full Role)** | `security.py`, `server.py`, `worker.py`, `tests/test_security.py` | IETF RFC 9334 (RATS) challenge-nonce + HMAC-SHA256 workload/hardware attestation; `INTERCOMPUTE_REQUIRE_ATTESTATION` gate; per-IP sliding-window rate limiting (`429`); cross-renter job/artifact ownership isolation; security audit log (`security_events`); container least-privilege isolation (`--network=none`, `--read-only`, `--cap-drop=ALL`, `no-new-privileges`, `65534:65534`); PNG header/CRC32 validation. |
| **2** | **Coordinator & Credit Ledger** | `server.py` | Multi-renter accounts (`INTERCOMPUTE_RENTERS`), worker token registry (`INTERCOMPUTE_WORKERS`), SQLite WAL schema & migrations, atomic `BEGIN IMMEDIATE` credit reservation/settlement/cancellation refunds, idempotent `finish`, and live `ledgerBalanced` invariant check (`available + reserved + spent == STARTING_CREDITS`). |
| **3** | **Risk-Adjusted Scheduler & Recovery** | `scheduler.py`, `server.py`, `tests/test_recovery.py`, `tests/test_scheduler_and_checkpoint.py` | Upload-aware risk-adjusted placement cost $J(i, k)$ factoring uplink Mbps, payload size, and worker churn rate; 20s lease heartbeats, 3-attempt retries, `recovery_seconds` measurement, and live **Goodput-to-Overhead Ratio (GOR)** tracking. |
| **4** | **ML Compute & Checkpointing** | `train.py`, `worker.py`, `Dockerfile` | Fixed deterministic MNIST CNN sweep (6 preset learning rates, 1–5 epochs) + `--checkpoint-dir` / `--resume` per-epoch state saving and coordinator upload so interrupted ML trials resume from the last saved epoch. |
| **5** | **Blender & Worker Runtime** | `render_blender.py`, `worker.py`, `Dockerfile.blender` | Procedural 60-frame GPU turntable in Blender 4.5.3 Cycles CUDA, up to 24 frames per job, individual PNG frame endpoints, ZIP archive export, and graceful `SIGINT`/`SIGTERM` GPU release (`Owner reclaimed GPU`). |
| **6** | **Telemetry Frontend & Integration Verification** | `web/index.html`, `web/app.js`, `web/style.css`, `provider_web/*`, `tests/` | Zero-dependency control plane with live SVG sweep charts, interactive Blender turntable player, GOR/recovery/RATS/$J(i,k)$ telemetry, local Provider Dashboard (`provider.py`), job filtering, frame modal, ZIP export, and end-to-end failover/isolation integration tests (36 total suite tests). |

---

## 4. Verification Summary

Run the full automated suite before presenting:

```bash
python3 -m unittest discover -s tests -v
```

- `tests/test_recovery.py`: lease expiry retry & single credit settlement, deadline credit release, Blender capability matching & PNG/ZIP validation, custom CSV training & model export, multi-renter isolation & cancellation refunds.
- `tests/test_security.py`: RATS attestation verification & audit logging, rejection of unattested/forged/tampered/replayed claims (`403`), auth failure rate limiting (`429`), session cookie login/logout, `/api/health`, and persistent session secrets.
- `tests/test_scheduler_and_checkpoint.py`: $J(i, k)$ placement preference and persistence, ML epoch checkpoint upload & resume after lease expiration, and GOR/cluster metrics calculation.
- `tests/test_provider_auto.py`: Provider auto-detection across CUDA PyTorch, native Blender, Docker Blender, and live telemetry parsing.
