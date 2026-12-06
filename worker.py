"""Run InterCompute's bundled training and rendering workloads."""
import argparse
import base64
import json
import os
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import security

ROOT = Path(__file__).resolve().parent
STOP = threading.Event()
MAX_RUNTIME = 600
HEARTBEAT_SECONDS = 4


class AssignmentLost(Exception):
    pass


class Client:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.token = token
        self.uplink_mbps = None
        self._digest_mtimes = None
        self._digest_cache = None

    def _workload_digests(self):
        mtimes = tuple(
            (ROOT / name).stat().st_mtime_ns if (ROOT / name).is_file() else None
            for name in security.WORKLOAD_FILES
        )
        if mtimes != self._digest_mtimes or self._digest_cache is None:
            self._digest_cache = security.expected_workload_digests()
            self._digest_mtimes = mtimes
        return self._digest_cache

    def get(self, action):
        request = urllib.request.Request(
            f"{self.url}/api/worker/{action}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(request, timeout=4) as response:
            return json.load(response)

    def post(self, action, payload, timeout=None):
        if timeout is None:
            timeout = 45 if action in ("checkpoint", "finish", "input") else 6
        body = json.dumps(payload).encode()
        request = urllib.request.Request(
            f"{self.url}/api/worker/{action}", data=body,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 409:
                raise AssignmentLost() from error
            if 400 <= error.code < 500:
                detail = ""
                try:
                    raw_err = error.read()
                    parsed_err = json.loads(raw_err)
                    if isinstance(parsed_err, dict) and parsed_err.get("error"):
                        detail = f": {parsed_err['error']}"
                except Exception:
                    pass
                raise RuntimeError(f"Coordinator rejected {action} (HTTP {error.code}){detail}") from error
            raise
        if len(body) > 1024:
            elapsed = max(time.monotonic() - started, 1e-4)
            mbps = (len(body) * 8.0) / (elapsed * 1_000_000.0)
            self.uplink_mbps = round(min(max(mbps, 0.1), 10000.0), 2)
        return result

    def attested_capabilities(self, capabilities):
        challenge = self.get("challenge")
        claims = {
            "worker": challenge["worker"],
            "nonce": challenge["nonce"],
            "gpu": capabilities["gpu"],
            "mode": capabilities["mode"],
            "services": capabilities["services"],
            "digests": self._workload_digests(),
            "timestamp": time.time(),
        }
        claims["signature"] = security.sign_evidence(self.token, claims)
        result = dict(capabilities, attestation=claims)
        if self.uplink_mbps is not None:
            result["uplink_mbps"] = self.uplink_mbps
        return result


def parse_training_metrics(logs):
    """Return the last valid training metrics JSON object from mixed stdout/stderr logs."""
    for line in reversed(logs.splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and "accuracy" in data and "seconds" in data:
            return data
    return None


def execute(client, trial, image, blender):
    assignment = {key: trial[key] for key in ("id", "assignment")}
    name = f"intercompute-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        if trial.get("custom"):
            rendering = trial["kind"] == "blender"
            if rendering and not image:
                return "fail", dict(assignment, error="Uploaded Blender scenes require an isolated renderer")
            source = folder / ("input.blend" if rendering else "input.csv")
            data = client.post("input", assignment)
            source.write_bytes(base64.b64decode(data["data"], validate=True))
        return run_task(client, trial, assignment, name, image, blender, folder)


def run_task(client, trial, assignment, name, image, blender, directory):
    rendering = trial.get("kind") == "blender"
    output_dir = directory / "render"
    destination = output_dir / "frame.png"
    container_options = []
    container_user = "65534:65534"
    if rendering:
        output_dir.mkdir()
        flags = [str(trial["frame"]), "/output/frame.png" if image else str(destination)]
        native = [
            blender, "--background", "--factory-startup", "--disable-autoexec",
            "--python-exit-code", "1", "--threads", "2", "--python", str(ROOT / "render_blender.py"), "--",
        ]
        if image:
            container_user = f"{os.getuid()}:{os.getgid()}"
            container_options = ["--mount", f"type=bind,source={output_dir},target=/output"]
    else:
        ckpt_file = directory / "checkpoint.pt"
        if trial.get("checkpoint_b64"):
            ckpt_file.write_bytes(base64.b64decode(trial["checkpoint_b64"]))
        flags = ["--rate", str(trial["rate"]), "--epochs", str(trial["epochs"]),
                 "--checkpoint-dir", "/checkpoints" if image else str(directory)]
        if trial.get("checkpoint_b64"):
            flags.append("--resume")
        native = [os.environ.get("INTERCOMPUTE_PYTHON", sys.executable), str(ROOT / "train.py")]
        if image:
            container_user = f"{os.getuid()}:{os.getgid()}"
            container_options = ["--mount", f"type=bind,source={directory},target=/checkpoints"]
    if trial.get("custom"):
        if rendering:
            flags.extend(("--scene", "/input.blend"))
            container_options.extend(("--mount", f"type=bind,source={directory / 'input.blend'},target=/input.blend,readonly"))
        else:
            flags.extend(("--dataset", "/checkpoints/input.csv" if image else str(directory / "input.csv"),
                          "--model", trial["model"]))
    if image:
        command = [
            "docker", "run", "--rm", "--name", name, "--pull=never", "--gpus", "device=0",
            "--network=none", "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", container_user,
            "--pids-limit", "128", "--memory", "4g", "--cpus", "2",
            *container_options, image, *flags,
        ]
    else:
        command = [*native, *flags]
    started = time.monotonic()
    last_heartbeat = started
    last_uploaded_epoch = trial.get("checkpoint_epoch", 0) or 0
    log_buffer = b""
    log_path = directory / "worker.log"
    with log_path.open("wb") as output, log_path.open("rb") as log:
        process = subprocess.Popen(command, cwd=ROOT, stdout=output, stderr=output)
        try:
            while process.poll() is None:
                if STOP.wait(0.25):
                    return "release", assignment
                now = time.monotonic()
                if not rendering:
                    while chunk := log.read(65536):
                        log_buffer += chunk
                    if b"\n" in log_buffer:
                        *lines, log_buffer = log_buffer.split(b"\n")
                        for raw_line in lines:
                            line = raw_line.decode(errors="replace").strip()
                            if not line:
                                continue
                            try:
                                event = json.loads(line)
                            except ValueError:
                                continue
                            if event.get("event") == "checkpoint" and event.get("epoch", 0) > last_uploaded_epoch:
                                ckpt_path = directory / "checkpoint.pt"
                                if ckpt_path.is_file():
                                    encoded = base64.b64encode(ckpt_path.read_bytes()).decode("ascii")
                                    try:
                                        client.post("checkpoint", dict(assignment, epoch=event["epoch"], checkpoint_b64=encoded))
                                        last_uploaded_epoch = event["epoch"]
                                        print(f"Checkpoint uploaded · epoch {event['epoch']}/{trial['epochs']}", flush=True)
                                    except AssignmentLost:
                                        raise
                                    except Exception as error:
                                        print(f"Checkpoint upload failed (continuing): {error}", file=sys.stderr, flush=True)
                if now - started >= MAX_RUNTIME:
                    return "fail", dict(assignment, error="Workload exceeded 10 minutes")
                if now - last_heartbeat >= HEARTBEAT_SECONDS:
                    client.post("heartbeat", assignment)
                    last_heartbeat = time.monotonic()
            size = log.seek(0, os.SEEK_END)
            log.seek(max(0, size - (128 * 1024 if trial.get("custom") and not rendering else 8192)))
            logs = log.read().decode(errors="replace").strip()
            if process.returncode != 0:
                print(logs, file=sys.stderr, flush=True)
                return "fail", dict(assignment, error="Worker process failed. See the worker log.")
            if rendering:
                if not destination.is_file() or not 0 < destination.stat().st_size <= 1024 * 1024:
                    return "fail", dict(assignment, error="Blender did not produce a frame within the size limit")
                png = base64.b64encode(destination.read_bytes()).decode("ascii")
                finish_payload = dict(assignment, png=png, seconds=time.monotonic() - started)
                if client.uplink_mbps is not None:
                    finish_payload["uplink_mbps"] = client.uplink_mbps
                return "finish", finish_payload
            metrics = parse_training_metrics(logs)
            if metrics is not None:
                finish_payload = dict(assignment, accuracy=metrics["accuracy"], seconds=metrics["seconds"])
                if trial.get("custom"):
                    finish_payload["model"] = metrics.get("model")
                if client.uplink_mbps is not None:
                    finish_payload["uplink_mbps"] = client.uplink_mbps
                return "finish", finish_payload
            return "fail", dict(assignment, error="Training did not return valid metrics")
        finally:
            if process.poll() is None:
                try:
                    if image:
                        subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=8, check=False)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True, help="Public HTTPS coordinator origin (e.g. https://...)")
    parser.add_argument("--image", default="intercompute-trainer:local")
    parser.add_argument("--native", action="store_true", help="Run bundled workloads without container isolation")
    parser.add_argument("--blender", help="Path to Blender when using --native")
    parser.add_argument("--blender-image", help="Local Blender worker image in container mode")
    parser.add_argument("--allow-scene-uploads", action="store_true", help="Accept uploaded scenes in a Linux Blender container")
    parser.add_argument("--training-only", action="store_true", help="Offer only ML training")
    parser.add_argument("--render-only", action="store_true", help="Offer only the Blender service")
    args = parser.parse_args()
    try:
        args.url = security.validate_public_coordinator_url(args.url)
    except ValueError as error:
        parser.error(str(error))
    token = os.environ.get("INTERCOMPUTE_WORKER_TOKEN")
    if not token:
        parser.error("Set INTERCOMPUTE_WORKER_TOKEN")
    if os.name == "nt" and not args.native:
        parser.error("Use --native on Windows, or run the container worker from Linux")
    if args.allow_scene_uploads and not args.blender_image:
        parser.error("--allow-scene-uploads requires --blender-image")
    if (args.blender and not args.native) or (args.blender_image and args.native):
        parser.error("Use --blender with --native or --blender-image in container mode")
    blender = shutil.which(args.blender or "blender") if args.native else None
    if blender:
        blender = str(Path(blender).resolve())
    if args.blender and blender is None:
        parser.error("Blender executable could not be found")
    if args.training_only and (args.blender or args.blender_image or args.render_only):
        parser.error("--training-only cannot be combined with Blender options")
    rendering = not args.training_only and bool(blender or args.blender_image)
    if args.render_only and not rendering:
        parser.error("Provide --blender-image or a native Blender executable for --render-only")
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, lambda *_: STOP.set())
    try:
        gpu = subprocess.check_output(
            ["nvidia-smi", "--id=0", "--query-gpu=name", "--format=csv,noheader"],
            text=True, timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError) as error:
        print(f"GPU detection failed (nvidia-smi): {error}", file=sys.stderr, flush=True)
        raise SystemExit(1)
    if not gpu:
        print("GPU detection failed (nvidia-smi): no GPU reported", file=sys.stderr, flush=True)
        raise SystemExit(1)
    image = None if args.native else args.image
    for required_image in (image if not args.render_only and not args.training_only else None, args.blender_image):
        if required_image:
            try:
                subprocess.run(
                    ["docker", "image", "inspect", required_image],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError):
                print(f"Docker image '{required_image}' is not available locally.", file=sys.stderr, flush=True)
                raise SystemExit(1)
    services = [] if args.render_only else ["training"]
    if rendering:
        services.append("blender")
    if not args.render_only:
        services.append("training-upload")
    if args.allow_scene_uploads:
        services.append("blender-upload")
    capabilities = {"gpu": gpu, "mode": "native" if args.native else "container", "services": services}
    client = Client(args.url, token)
    connected = False
    while not STOP.is_set():
        try:
            trial = client.post("claim", client.attested_capabilities(capabilities))["trial"]
            if not connected:
                print(f"Worker online · {gpu} · {capabilities['mode']} · {', '.join(services)}", flush=True)
                connected = True
            if trial is None:
                STOP.wait(1)
                continue
            is_frame = trial.get("kind") == "blender"
            label = f"frame {trial['frame']}" if is_frame else f"learning rate {trial['rate']}"
            cost_note = f" · J={trial['placement_cost']:.2f}" if trial.get("placement_cost") is not None else ""
            resume_note = f" · resume ep {trial['checkpoint_epoch']}" if trial.get("checkpoint_epoch") else ""
            print(f"Running task {trial['id']} · {label}{cost_note}{resume_note}", flush=True)
            task_image = args.blender_image if is_frame else image
            action, payload = execute(client, trial, task_image, blender)
            for attempt in range(3):
                try:
                    client.post(action, payload)
                    break
                except (urllib.error.URLError, TimeoutError, ConnectionError):
                    if attempt == 2:
                        raise
                    time.sleep(1)
            print(f"Task {trial['id']} · {action}", flush=True)
            if action == "finish":
                detail = f"Result uploaded in {payload['seconds']:.2f} s"
                if "accuracy" in payload:
                    detail += f" · validation accuracy {payload['accuracy'] * 100:.2f}%"
                if client.uplink_mbps is not None:
                    detail += f" · uplink {client.uplink_mbps:.1f} Mbps"
                print(detail, flush=True)
        except AssignmentLost:
            print("Assignment expired. Returning to the queue.", flush=True)
        except RuntimeError as error:
            connected = False
            print(f"Worker auth/attestation error: {error}", file=sys.stderr, flush=True)
            STOP.wait(5)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            connected = False
            print(f"Coordinator unavailable: {error}", file=sys.stderr, flush=True)
            STOP.wait(2)
    try:
        pause_payload = dict(capabilities, uplink_mbps=client.uplink_mbps) if client.uplink_mbps is not None else capabilities
        client.post("pause", pause_payload)
    except OSError:
        pass


if __name__ == "__main__":
    main()
