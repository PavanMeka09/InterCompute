# InterCompute semester presentation

InterCompute lets students run ML training sweeps and Blender animation renders on enrolled NVIDIA GPUs. Both services share a coordinator, expiring assignments, recovery, and a test-credit ledger.

## Six workstreams

| Workstream | Presentable contribution |
|---|---|
| Security | Renter authentication, job and artifact ownership, per-worker tokens, constrained containers, and access-control tests. |
| Coordinator and credits | Persistent job history, isolated wallets, cancellation, and one atomic settlement per accepted result. |
| Scheduling and recovery | Capability matching, leases, interrupted task reassignment, and measured queue wait from lease expiry to reassignment. |
| ML runtime | Fixed public MNIST training sweep and ranked accuracy results. |
| Blender and worker runtime | CUDA turntable rendering, individual frame previews, ZIP export, and worker setup. |
| Telemetry frontend & integration verification | Live telemetry UI (GOR, RATS, $J(i,k)$, uplink/churn, SVG sweep charts, turntable player), local Provider Dashboard, multi-worker failover testing, and 36-test regression verification. |

These are ownership areas for the presentation. Record actual implementation contributions separately.

## Live demo

Configure `INTERCOMPUTE_WORKERS` for worker tokens, `INTERCOMPUTE_RENTERS` for multiple isolated renter accounts, and optionally `INTERCOMPUTE_REQUIRE_ATTESTATION=1` to enforce the RATS attestation gate.

1. Open the dashboard and point out the registered GPU, RATS attestation badge, uplink/churn telemetry, and supported services.
2. Submit an ML sweep with two learning rates. Compare the measured accuracy and runtime.
3. Queue four Blender frames. Let one worker save a frame, then terminate it while it renders the next. Wait for lease expiry and let a second enrolled worker claim the unfinished frame. On a single laptop, use two worker processes and disclose that both share one GPU.
4. Open the completed frames, download their ZIP, and show the increased attempt count and credit balance. Report the queue wait separately from the time spent waiting for the lease to expire.
5. Show a second renter's empty history and independent credits. Cancel an unfinished job and show the released reservation.

Run `python -m unittest discover -s tests -v` before the presentation. The automated checks cover stale and duplicate completions, expiry, cross-renter access, cancellation refunds, and render ZIP contents.

## Research connection

GhostInTheMachine motivates the recovery, scheduling, and security design. InterCompute preserves completed Blender frames, resumes interrupted ML training from the last uploaded epoch checkpoint, scores worker placement with $J(i, k)$ using observed uplink Mbps and churn rate, tracks Goodput-to-Overhead Ratio (GOR), and enforces RATS-inspired challenge/evidence attestation in `security.py`. See [PRESENTATION.md](PRESENTATION.md) for the full 6-workstream breakdown and architecture diagram.

For the report, distinguish a native GPU demo with two worker processes from a two-laptop measurement. Report Docker GPU execution only after it has been tested on a compatible host.
