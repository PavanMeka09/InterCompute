# InterCompute

InterCompute turns spare student GPUs into a campus lab for comparing ML training configurations. The first service trains a fixed digit classifier on public MNIST data. Students choose learning rates and epochs, then compare validation accuracy and runtime. The coordinator assigns trials to compatible workers and settles test credits when results arrive.

## Start the coordinator

Requires Python 3.10 or later. The coordinator and its SQLite database use the Python standard library.

```bash
export INTERCOMPUTE_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(18))')"
export WORKER_A="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export WORKER_B="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export INTERCOMPUTE_WORKERS="{\"laptop-a\":\"$WORKER_A\",\"laptop-b\":\"$WORKER_B\"}"
python server.py
```

Open your coordinator's public HTTPS origin and sign in as `student` with the configured password (or configure `INTERCOMPUTE_RENTERS` for multiple isolated renter accounts). By default (`public_only=True`), the coordinator binds loopback (`127.0.0.1`) behind a public HTTPS reverse proxy or tunnel and rejects direct local/LAN HTTP traffic; workers (`worker.py` and `provider.py`) enforce public `https://` coordinator URLs only. To enforce the RATS-inspired challenge/evidence attestation gate (`security.py`), set `INTERCOMPUTE_REQUIRE_ATTESTATION=1` on the coordinator.

## Start a container worker

On a Linux laptop with a working NVIDIA driver, Docker, and the NVIDIA Container Toolkit, build the image once and start the worker. The build downloads the public MNIST archives. The training container uses the first GPU, has networking disabled, and runs unprivileged with a read-only root filesystem and resource limits. The host worker polls the coordinator outside the training container.

```bash
docker build -t intercompute-trainer:local .
INTERCOMPUTE_WORKER_TOKEN="$WORKER_A" python worker.py --url http://127.0.0.1:8000
```

On the second laptop, use its own token and the same image. To stop accepting work and release a running trial, press Ctrl+C in the worker terminal.

### Native smoke-test worker

For a trusted local development machine with CUDA-enabled PyTorch, the bundled trainer can run directly for a GPU smoke test. This mode runs without container isolation and the dashboard labels it as native.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python torch --index-url https://download.pytorch.org/whl/cu128
.venv/bin/python train.py --prepare
INTERCOMPUTE_WORKER_TOKEN="$WORKER_A" .venv/bin/python worker.py --native
```

## Demonstrate recovery

1. Start two workers and queue six configurations with five epochs.
2. Once both workers start a trial, disconnect or kill one worker. Ctrl+C demonstrates an immediate owner release instead.
3. Its unrenewed lease expires after 20 seconds. When the remaining worker is free, it resumes the interrupted ML trial from the last uploaded epoch checkpoint (or restarts from epoch 1 if no checkpoint was uploaded yet). The dashboard shows its increased attempt count and recovery latency.
4. Compare the ranked results and each host's earned credits. The renter spends six credits for six completed trials, including trials retried after failure.

Jobs expire after 30 minutes and tasks stop retrying after three attempts. Unused reservations become available again. The coordinator retains completed results and credits in `data/intercompute.sqlite`. Each accepted completion and its credit transfer use one database transaction. Results from stale attempts cannot settle a payment.

```bash
python -m unittest discover -s tests -v
```

## Blender rendering

Choose **Blender render** on the dashboard. The built-in GPU turntable has 60 frames. Submit up to 24 consecutive frames at a time. Each frame costs one test credit and produces a 640 × 360 PNG. Preview frames as they arrive or download the available frames as a ZIP. Completed frames stay available if a worker disconnects. The coordinator retries only unfinished frames.

### Native renderer

Install Blender 4.5 LTS and use a laptop with NVIDIA CUDA support. A render-only worker doesn't need PyTorch.

```bash
INTERCOMPUTE_WORKER_TOKEN="$WORKER_A" python worker.py --native --render-only \
  --blender /path/to/blender --url http://127.0.0.1:8000
```

Omit `--render-only` to offer both services from a native worker with PyTorch and MNIST installed. If Blender is on your PATH, `--blender` is optional.

### Container renderer

Use Linux with Docker and the NVIDIA Container Toolkit. The Blender container runs its bundled scene with networking disabled and writes into a dedicated temporary output directory.

```bash
docker build -f Dockerfile.blender -t intercompute-blender:local .
INTERCOMPUTE_WORKER_TOKEN="$WORKER_A" python worker.py --render-only \
  --blender-image intercompute-blender:local --url http://127.0.0.1:8000
```

Omit `--render-only` to offer both services from a container worker. Both images must then be built locally. Arbitrary `.blend` uploads (uncompressed, up to 2 MiB with packed assets and an active camera) are supported on opted-in Linux container workers started with `--allow-scene-uploads`; custom CSV classification uploads (up to 256 KiB) are supported on ML workers.

## Semester presentation

See the [presentation runbook](SEMESTER_DEMO.md) for the six workstreams, demo sequence, and research scope.

For multiple renters, set `INTERCOMPUTE_RENTERS` to a JSON object mapping usernames to passwords. `INTERCOMPUTE_PASSWORD` still configures the legacy `student` account, which owns jobs created before renter isolation was added. Each account gets its own test-credit balance and can access only its job history and render outputs. Set `INTERCOMPUTE_WORKERS` to a JSON object mapping worker IDs to distinct tokens, and set `INTERCOMPUTE_REQUIRE_ATTESTATION=1` to reject unattested worker claims with HTTP `403` and log them to the dashboard security log. Configure distinct credentials and use HTTPS outside loopback. Worker status is shared, while the earnings displayed to each renter cover only that renter's jobs.
