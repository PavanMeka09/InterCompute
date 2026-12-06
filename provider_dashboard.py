"""Local browser interface for the existing provider executable."""
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import security

ROOT = Path(__file__).resolve().parent
MNIST_FILES = (
    "train-images-idx3-ubyte.gz",
    "train-labels-idx1-ubyte.gz",
    "t10k-images-idx3-ubyte.gz",
    "t10k-labels-idx1-ubyte.gz",
)


def coordinator_origin(raw):
    return security.validate_public_coordinator_url(raw)


def find_blender(default_blender=None, override=""):
    """Locate a Blender executable from explicit override, default, PATH, or common install dirs."""
    candidate = (override or "").strip().strip('"') or default_blender
    if candidate:
        resolved = shutil.which(candidate) or (candidate if Path(candidate).is_file() else None)
        if resolved:
            return str(Path(resolved).resolve())
        return None
    on_path = shutil.which("blender")
    if on_path:
        return str(Path(on_path).resolve())
    exe_name = "blender.exe" if os.name == "nt" else "blender"
    search_patterns = [
        *(base / "data" / "tools" / "blender-*" / exe_name for base in (Path.cwd(), ROOT, Path.home() / "InterCompute")),
        Path.home() / "blender-*" / exe_name,
    ]
    if os.name == "nt":
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        search_patterns.append(pf / "Blender Foundation" / "Blender *" / exe_name)
    else:
        search_patterns.extend([
            Path("/opt") / "blender*" / exe_name,
            Path.home() / ".local" / "bin" / exe_name,
            Path("/snap/bin") / exe_name,
        ])
    for pattern in search_patterns:
        matches = [pattern] if "*" not in str(pattern) else sorted(pattern.parent.parent.glob(f"{pattern.parent.name}/{pattern.name}"), reverse=True)
        for match in matches:
            if match.is_file() and (os.name == "nt" or os.access(match, os.X_OK)):
                return str(match.resolve())
    return None


def find_ml_runtime():
    """Detect (python_executable, mnist_dataset_dir) if CUDA PyTorch and MNIST data are available."""
    env_py = os.environ.get("INTERCOMPUTE_PYTHON")
    env_data = os.environ.get("INTERCOMPUTE_DATASET")
    if env_py and env_data:
        return env_py, env_data

    bases = (Path.cwd(), ROOT, Path.home() / "InterCompute")
    dataset_dir = None
    for candidate_dir in (
        Path(env_data) if env_data else None,
        *(base / "data" / "mnist" for base in bases),
    ):
        if candidate_dir and all((candidate_dir / f).is_file() for f in MNIST_FILES):
            dataset_dir = str(candidate_dir.resolve())
            break
    if not dataset_dir:
        return None, None

    py_candidates = []
    if env_py:
        py_candidates.append(env_py)
    for base in bases:
        venv_py = base / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if venv_py.is_file():
            py_candidates.append(str(venv_py))
    if not getattr(sys, "frozen", False):
        py_candidates.append(sys.executable)

    seen = set()
    for py in py_candidates:
        if not py or py in seen:
            continue
        seen.add(py)
        try:
            res = subprocess.run(
                [py, "-c", "import torch; raise SystemExit(0 if torch.cuda.is_available() else 1)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0:
                return py, dataset_dir
        except (OSError, subprocess.SubprocessError):
            continue
    return None, None


def has_docker_blender():
    """Return True on Linux if Docker and intercompute-blender:local image exist."""
    if os.name == "nt" or not shutil.which("docker"):
        return False
    try:
        res = subprocess.run(
            ["docker", "image", "inspect", "intercompute-blender:local"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class ProviderSession:
    def __init__(self, default_blender):
        self.default_blender = find_blender(default_blender)
        self.process = None
        self.activity = deque(maxlen=80)
        self.lock = threading.Lock()
        self.status = "Stopped"
        self.task = None
        self.completed = 0
        self.failed = 0
        self.claims = 0
        self.checkpoints = 0
        self.total_compute_seconds = 0.0
        self.last_task_seconds = None
        self.last_uplink_mbps = None
        self.last_placement_cost = None
        self.active_mode = None
        self.last_error = None
        self.started_at = None
        self.gpu = None
        self.ml_python = None
        self.ml_dataset = None
        self.docker_blender = False
        self.stop_gpu = threading.Event()
        threading.Thread(target=self.poll_gpu, daemon=True).start()
        threading.Thread(target=self.probe_runtimes, daemon=True).start()

    def probe_runtimes(self):
        ml_py, ml_data = find_ml_runtime()
        docker_bl = has_docker_blender()
        with self.lock:
            self.ml_python = ml_py
            self.ml_dataset = ml_data
            self.docker_blender = docker_bl

    def poll_gpu(self):
        while not self.stop_gpu.is_set():
            gpu_info = None
            try:
                result = subprocess.check_output(
                    ["nvidia-smi", "--id=0",
                     "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit,clocks.current.graphics",
                     "--format=csv,noheader,nounits"], text=True, timeout=3,
                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                parts = [value.strip() for value in result.strip().split(",")]
                if len(parts) >= 8:
                    gpu_info = dict(
                        name=parts[0], usage=parts[1], used=parts[2], total=parts[3], temp=parts[4],
                        power=parts[5], powerLimit=parts[6], clockMhz=parts[7],
                    )
            except (OSError, subprocess.SubprocessError, ValueError):
                gpu_info = None
            if gpu_info is None:
                try:
                    result = subprocess.check_output(
                        ["nvidia-smi", "--id=0", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                         "--format=csv,noheader,nounits"], text=True, timeout=3,
                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    name, usage, used, total, temp = [value.strip() for value in result.strip().split(",")]
                    gpu_info = dict(name=name, usage=usage, used=used, total=total, temp=temp)
                except (OSError, subprocess.SubprocessError, ValueError):
                    gpu_info = None
            self.gpu = gpu_info
            self.stop_gpu.wait(4)

    def detected_services(self, blender_override=""):
        blender = find_blender(self.default_blender, blender_override)
        ml_ready = bool(self.ml_python and self.ml_dataset)
        services = []
        if ml_ready:
            services.extend(["training", "training-upload"])
        if blender or self.docker_blender:
            services.append("blender")
        if self.docker_blender:
            services.append("blender-upload")
        return {
            "blender": blender or "",
            "mlReady": ml_ready,
            "dockerBlender": self.docker_blender,
            "services": services,
        }

    def snapshot(self):
        with self.lock:
            caps = self.detected_services()
            uptime = round(time.time() - self.started_at, 1) if self.started_at is not None else 0.0
            avg_task = round(self.total_compute_seconds / self.completed, 2) if self.completed > 0 else None
            return {
                "status": self.status, "task": self.task, "completed": self.completed,
                "activity": list(self.activity), "gpu": self.gpu,
                "blender": caps["blender"],
                "linux": os.name != "nt",
                "mlReady": caps["mlReady"],
                "dockerBlender": caps["dockerBlender"],
                "services": caps["services"],
                "stats": {
                    "startedAt": self.started_at,
                    "uptimeSeconds": uptime,
                    "claims": self.claims,
                    "completed": self.completed,
                    "failed": self.failed,
                    "checkpoints": self.checkpoints,
                    "totalComputeSeconds": round(self.total_compute_seconds, 1),
                    "avgTaskSeconds": avg_task,
                    "lastTaskSeconds": self.last_task_seconds,
                    "lastUplinkMbps": self.last_uplink_mbps,
                    "lastPlacementCost": self.last_placement_cost,
                    "mode": self.active_mode,
                    "lastError": self.last_error,
                },
            }

    def start(self, data):
        for key in ("url", "token", "blender"):
            if not isinstance(data.get(key, ""), str):
                raise ValueError("Invalid provider settings.")
        url = coordinator_origin(data.get("url", ""))
        token = data.get("token", "").strip()
        if not token or len(token) > 512:
            raise ValueError("Enter the provider token from the coordinator operator.")

        with self.lock:
            if self.process is not None:
                raise ValueError("Stop the current worker before starting another.")
            ml_py, ml_data = self.ml_python, self.ml_dataset
            docker_bl = self.docker_blender

        blender_input = data.get("blender", "").strip().strip('"')
        blender = find_blender(self.default_blender, blender_input)
        if blender_input and not blender:
            raise ValueError("The specified Blender executable could not be found.")
        has_ml = bool(ml_py and ml_data)
        has_blender = bool(blender)
        prefer_docker_blender = bool(data.get("useDockerBlender"))

        if not has_ml and not has_blender and not docker_bl:
            raise ValueError("No supported GPU runtime detected. Install Blender 4.5 LTS (or enter its path) or CUDA PyTorch.")

        args = ["--url", url]
        if docker_bl and (prefer_docker_blender or (not has_ml and not blender_input)):
            args.extend(("--render-only", "--blender-image", "intercompute-blender:local", "--allow-scene-uploads"))
        else:
            args.append("--native")
            if has_blender and has_ml:
                args.extend(("--blender", blender))
            elif has_blender:
                args.extend(("--blender", blender, "--render-only"))
            elif has_ml:
                args.append("--training-only")

        executable = [sys.executable] if getattr(sys, "frozen", False) else [
            sys.executable, str(ROOT / "provider.py"),
        ]
        environment = dict(
            os.environ,
            INTERCOMPUTE_WORKER_TOKEN=token,
            PYTHONUNBUFFERED="1",
            PYTHONIOENCODING="utf-8",
        )
        if has_ml:
            environment["INTERCOMPUTE_PYTHON"] = ml_py
            environment["INTERCOMPUTE_DATASET"] = ml_data

        with self.lock:
            if self.process is not None:
                raise ValueError("Stop the current worker before starting another.")
            self.process = subprocess.Popen(
                [*executable, *args], env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            self.status = "Connecting"
            self.task = None
            self.activity.clear()
            self.completed = 0
            self.failed = 0
            self.claims = 0
            self.checkpoints = 0
            self.total_compute_seconds = 0.0
            self.last_task_seconds = None
            self.last_uplink_mbps = None
            self.last_placement_cost = None
            self.active_mode = None
            self.last_error = None
            self.started_at = time.time()
            threading.Thread(target=self.collect, args=(self.process, token), daemon=True).start()

    def collect(self, process, token):
        with process.stdout:
            for raw in process.stdout:
                line = raw.strip().replace(token, "[redacted]")
                if not line:
                    continue
                with self.lock:
                    self.activity.append({"time": time.time(), "text": line[:320]})
                    if self.status == "Stopping":
                        continue
                    if line.startswith("Worker online"):
                        self.status = "Available"
                        self.last_error = None
                        parts = [p.strip() for p in line.split("·")]
                        if len(parts) >= 3:
                            self.active_mode = parts[2]
                    elif line.startswith("Running task"):
                        self.task = line
                        self.claims += 1
                        self.status = "Working"
                        cost_match = re.search(r"J=([0-9]+(?:\.[0-9]+)?)", line)
                        if cost_match:
                            self.last_placement_cost = float(cost_match.group(1))
                    elif line.startswith("Checkpoint uploaded"):
                        self.checkpoints += 1
                    elif line.startswith("Result uploaded in "):
                        sec_match = re.search(r"Result uploaded in ([0-9]+(?:\.[0-9]+)?) s", line)
                        if sec_match:
                            secs = float(sec_match.group(1))
                            self.last_task_seconds = secs
                            self.total_compute_seconds += secs
                        up_match = re.search(r"uplink ([0-9]+(?:\.[0-9]+)?) Mbps", line)
                        if up_match:
                            self.last_uplink_mbps = float(up_match.group(1))
                    elif line.startswith("Task ") or line.startswith("Assignment expired"):
                        self.task = None
                        if line.endswith(" · finish"):
                            self.completed += 1
                        elif line.endswith(" · fail") or line.endswith(" · release") or line.startswith("Assignment expired"):
                            self.failed += 1
                        self.status = "Available"
                    elif line.startswith("Coordinator unavailable") or line.startswith("Worker auth/attestation error"):
                        self.task = None
                        self.last_error = line[:240]
                        self.status = "Error" if line.startswith("Worker auth/attestation error") else "Reconnecting"
        code = process.wait()
        with self.lock:
            self.status = "Stopped" if self.status == "Stopping" or not code else "Error"
            self.task = None
            self.process = None
            self.started_at = None

    def stop(self):
        with self.lock:
            process = self.process
            if process is None or process.poll() is not None or self.status == "Stopping":
                return
            self.status = "Stopping"
            try:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
            except OSError:
                process.terminate()


def run(default_blender=None):
    session = ProviderSession(default_blender)
    secret = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def send(self, status, content, mime="application/json"):
            if mime == "application/json":
                content = json.dumps(content).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)

        def authorized(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def authorized_api(self):
            return self.authorized() and hmac.compare_digest(
                self.headers.get("X-Provider-Session", "").encode(), secret.encode(),
            )

        def do_GET(self):
            assets = {"/": ("index.html", "text/html; charset=utf-8"),
                      "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                      "/style.css": ("style.css", "text/css; charset=utf-8"),
                      "/favicon.svg": ("favicon.svg", "image/svg+xml")}
            if self.authorized() and self.path in assets:
                filename, mime = assets[self.path]
                return self.send(200, (ROOT / "provider_web" / filename).read_bytes(), mime)
            if self.path == "/api/status" and self.authorized_api():
                return self.send(200, session.snapshot())
            self.send(404, {"error": "Not found."})

        def do_POST(self):
            if not self.authorized_api() or self.headers.get_content_type() != "application/json":
                return self.send(403, {"error": "Open the local dashboard from the provider app."})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError("Invalid request size.")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("Invalid provider settings.")
                if self.path == "/api/start":
                    session.start(data)
                elif self.path == "/api/stop":
                    session.stop()
                else:
                    return self.send(404, {"error": "Not found."})
                self.send(200, session.snapshot())
            except (ValueError, OSError) as error:
                self.send(400, {"error": str(error)})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/#{secret}"
        print("Opening the local provider dashboard. Keep this window open.", flush=True)
        print(f"Open this address on this laptop: {url}", flush=True)
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        finally:
            session.stop_gpu.set()
            session.stop()
            if session.process is not None:
                try:
                    session.process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    session.process.kill()
