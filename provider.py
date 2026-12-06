"""Interactive launcher for the Windows and Linux provider downloads."""
import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import worker


def main():
    if getattr(sys, "frozen", False):
        if os.name == "nt":
            # Child processes need their own DLL search path, not the bundle's.
            import ctypes
            ctypes.windll.kernel32.SetDllDirectoryW(None)
        elif "LD_LIBRARY_PATH_ORIG" in os.environ:
            os.environ["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH_ORIG"]
        else:
            os.environ.pop("LD_LIBRARY_PATH", None)

    if sys.argv[1:] == ["--prepare-ml"]:
        python = os.environ.get("INTERCOMPUTE_PYTHON")
        dataset = os.environ.get("INTERCOMPUTE_DATASET")
        if not python or not dataset:
            raise SystemExit("Set INTERCOMPUTE_PYTHON and INTERCOMPUTE_DATASET before preparing ML.")
        subprocess.run([python, str(worker.ROOT / "train.py"), "--prepare"], check=True)
        return
    if len(sys.argv) > 1:
        if getattr(sys, "frozen", False) and "--render-only" not in sys.argv and not {
            "--help", "-h",
        }.intersection(sys.argv):
            if not (os.environ.get("INTERCOMPUTE_PYTHON") and os.environ.get("INTERCOMPUTE_DATASET")):
                raise SystemExit("Set INTERCOMPUTE_PYTHON and INTERCOMPUTE_DATASET for ML, or use --render-only.")
        return worker.main()

    endpoint = input("Coordinator HTTPS URL: ").strip()
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise SystemExit("Enter the coordinator HTTPS address provided by your operator.")
    token = getpass.getpass("Provider token: ").strip()
    if not token:
        raise SystemExit("A provider token is required.")
    os.environ["INTERCOMPUTE_WORKER_TOKEN"] = token

    default_blender = shutil.which("blender")
    if not default_blender and os.name == "nt":
        installed = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Blender Foundation"
        candidates = sorted(installed.glob("Blender */blender.exe"), reverse=True)
        default_blender = str(candidates[0]) if candidates else None
    blender = input("Blender executable path [auto-detect, or '-' to skip]: ").strip().strip('"')
    blender = None if blender == "-" else blender or default_blender
    args = ["--native", "--url", endpoint]
    if blender:
        args.extend(("--blender", blender))
    if not (os.environ.get("INTERCOMPUTE_PYTHON") and os.environ.get("INTERCOMPUTE_DATASET")):
        if not blender:
            raise SystemExit("Install Blender, or configure the optional ML environment before starting.")
        args.append("--render-only")
    sys.argv[1:] = args
    worker.main()


if __name__ == "__main__":
    interactive = len(sys.argv) == 1
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        raise SystemExit(1) from None
    finally:
        if interactive and os.name == "nt":
            try:
                input("Press Enter to close.")
            except (EOFError, KeyboardInterrupt):
                pass
