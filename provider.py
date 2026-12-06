"""Interactive launcher for the Windows and Linux provider downloads."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import provider_dashboard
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

    default_blender = shutil.which("blender")
    if not default_blender and os.name == "nt":
        installed = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Blender Foundation"
        candidates = sorted(installed.glob("Blender */blender.exe"), reverse=True)
        default_blender = str(candidates[0]) if candidates else None
    provider_dashboard.run(default_blender)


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
