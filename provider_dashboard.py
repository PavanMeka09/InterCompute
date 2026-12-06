"""Local browser interface for the existing provider executable."""
import hmac
import ipaddress
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent


def coordinator_origin(raw):
    try:
        url = urlsplit(raw.strip())
        if (not url.hostname or url.username or url.password or url.path not in ("", "/")
                or url.query or url.fragment or any(c.isspace() for c in raw.strip())):
            raise ValueError()
        _ = url.port
        if url.scheme == "http" and url.hostname != "localhost":
            address = ipaddress.ip_address(url.hostname)
            if not (address.is_loopback or (address.version == 4 and any(address in subnet for subnet in (
                ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
                ipaddress.ip_network("192.168.0.0/16"),
            )))):
                raise ValueError()
        elif url.scheme not in ("http", "https"):
            raise ValueError()
        return f"{url.scheme}://{url.netloc}"
    except ValueError:
        raise ValueError("Enter an HTTPS coordinator URL, or an HTTP address on your private LAN.") from None


class ProviderSession:
    def __init__(self, default_blender):
        self.default_blender = default_blender
        self.process = None
        self.activity = deque(maxlen=80)
        self.lock = threading.Lock()
        self.status = "Stopped"
        self.task = None
        self.completed = 0
        self.gpu = None
        self.stop_gpu = threading.Event()
        threading.Thread(target=self.poll_gpu, daemon=True).start()

    def poll_gpu(self):
        while not self.stop_gpu.is_set():
            try:
                result = subprocess.check_output(
                    ["nvidia-smi", "--id=0", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                     "--format=csv,noheader,nounits"], text=True, timeout=3,
                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                name, usage, used, total, temp = [value.strip() for value in result.strip().split(",")]
                self.gpu = dict(name=name, usage=usage, used=used, total=total, temp=temp)
            except (OSError, subprocess.SubprocessError, ValueError):
                self.gpu = None
            self.stop_gpu.wait(4)

    def snapshot(self):
        with self.lock:
            return {"status": self.status, "task": self.task, "completed": self.completed,
                    "activity": list(self.activity), "gpu": self.gpu, "blender": self.default_blender or "",
                    "linux": os.name != "nt",
                    "mlReady": bool(os.environ.get("INTERCOMPUTE_PYTHON") and os.environ.get("INTERCOMPUTE_DATASET"))}

    def start(self, data):
        options = ("url", "token", "mode", "blender")
        if any(not isinstance(data.get(key, ""), str) for key in options):
            raise ValueError("Invalid provider settings.")
        url = coordinator_origin(data.get("url", ""))
        token = data.get("token", "").strip()
        if not token or len(token) > 512:
            raise ValueError("Enter the provider token from the coordinator operator.")
        mode = data.get("mode")
        blender = data.get("blender", "").strip().strip('"') or self.default_blender
        args = ["--url", url]
        if mode in ("native-render", "native-both", "native-ml"):
            args.append("--native")
            if mode != "native-ml":
                if not blender:
                    raise ValueError("Enter the full Blender executable path.")
                args.extend(("--blender", blender))
            if mode == "native-render":
                args.append("--render-only")
            elif not self.snapshot()["mlReady"]:
                raise ValueError("Set INTERCOMPUTE_PYTHON and INTERCOMPUTE_DATASET before starting ML.")
            if mode == "native-ml":
                args.append("--training-only")
        elif mode == "container-render" and os.name != "nt":
            args.extend(("--render-only", "--blender-image", "intercompute-blender:local", "--allow-scene-uploads"))
        else:
            raise ValueError("Choose a supported provider mode.")
        executable = [sys.executable] if getattr(sys, "frozen", False) else [
            sys.executable, str(ROOT / "provider.py"),
        ]
        environment = dict(os.environ, INTERCOMPUTE_WORKER_TOKEN=token, PYTHONUNBUFFERED="1",
                           PYTHONIOENCODING="utf-8")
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
                    elif line.startswith("Running task"):
                        self.task = line
                        self.status = "Working"
                    elif line.startswith("Task ") or line.startswith("Assignment expired"):
                        self.task = None
                        if line.endswith(" · finish"):
                            self.completed += 1
                        self.status = "Available"
                    elif line.startswith("Coordinator unavailable"):
                        self.task = None
                        self.status = "Reconnecting"
        code = process.wait()
        with self.lock:
            self.status = "Stopped" if self.status == "Stopping" or not code else "Error"
            self.task = None
            self.process = None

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
                      "/style.css": ("style.css", "text/css; charset=utf-8")}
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
