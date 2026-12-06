# InterCompute worker setup

Extract the worker ZIP, then open a terminal in the extracted folder. Only the
coordinator operator runs server.py. Each worker needs the coordinator's LAN URL
and its own registered worker token, shared privately. Keep the worker files
and coordinator on the same InterCompute version.

Install Python 3.10 or later and an NVIDIA driver. Run nvidia-smi -L to check
that the GPU is visible. For Blender, install Blender 4.5 LTS. Use a trusted
private demo network. Native workers run the bundled workloads directly.

## Windows PowerShell

```powershell
$env:INTERCOMPUTE_WORKER_TOKEN = '<your worker token>'
py -3 worker.py --native --render-only --blender '<full path to blender.exe>' --url http://192.168.1.50:8000
```

## Linux Bash

```bash
export INTERCOMPUTE_WORKER_TOKEN='<your worker token>'
python3 worker.py --native --render-only --blender /full/path/to/blender --url http://192.168.1.50:8000
```

Replace the sample IP with the coordinator's LAN IP. The dashboard should list
the worker as online once it connects. If it cannot connect, check that the
coordinator is listening on its LAN interface and that the network allows
connections between laptops.

## Enable ML training

Create a Python virtual environment and install a CUDA-enabled PyTorch build
appropriate for your NVIDIA driver. Use the virtual environment's Python for
these commands:

```text
python train.py --prepare
python worker.py --native --url http://192.168.1.50:8000
```

Keep the token in your environment. Include the same --blender argument as
above to offer both services. The dataset downloads during preparation.

The ZIP includes the worker and its bundled workload scripts. Python, drivers,
Blender, and PyTorch are installed on the destination laptop.
