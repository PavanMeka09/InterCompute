# InterCompute worker setup

Only the coordinator operator runs `server.py` behind a public HTTPS reverse proxy or tunnel. Each worker needs the coordinator's public HTTPS URL (`https://...`) and its own registered worker token, shared privately. Local network (`http://`, `localhost`, and private LAN IP) coordinator URLs are rejected. Keep the worker files and coordinator on the same InterCompute version.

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

## Provider dashboard (v0.4)

Run the Windows EXE or Linux x64 executable without arguments. It opens a
provider dashboard in your browser on that laptop. Keep the provider process
running. The dashboard shows GPU utilization, memory, temperature, recent
activity, the current task, and the number of results uploaded this session.

Enter the public HTTPS coordinator URL (`https://...`) and your individual provider token. Local HTTP and LAN IP addresses are disabled. The renter uses the coordinator's public HTTPS website in a browser and signs in with a renter account.

On the coordinator, configure a distinct token per laptop in
`INTERCOMPUTE_WORKERS`. Bind the coordinator to the LAN with
`INTERCOMPUTE_BIND=0.0.0.0`. Use the same code revision for the coordinator and
provider builds so workload verification can succeed.

### Choosing a provider service

| Dashboard option | Requirements |
| --- | --- |
| Bundled Blender rendering | NVIDIA driver and installed Blender on Windows or Linux. |
| ML training and CSV classifiers | Local CUDA-enabled PyTorch. Set `INTERCOMPUTE_PYTHON` to the absolute Python executable and `INTERCOMPUTE_DATASET` to a writable absolute directory. Run the executable with `--prepare-ml` once before connecting. |
| Bundled Blender and ML training | Both sets of requirements above. |
| Blender with scene uploads | Linux with Docker GPU support. Build `docker build -f Dockerfile.blender -t intercompute-blender:local .` from the current project. This option explicitly opts that machine in to uploaded scenes. |

Providers running the source can open the same dashboard with
`python provider.py`. To run a Linux upload worker without the dashboard, use
`python worker.py --render-only --blender-image intercompute-blender:local --allow-scene-uploads --url <coordinator-origin>` with the provider token in its environment.

## Renter uploads

For Blender, choose **Upload a Blender file**. Save an uncompressed `.blend`
of up to 2 MiB, pack its assets, and include a camera. The output is a ZIP of
640 × 360 frames. The renderer disables automatic script execution and requires
a container worker that opted in. Start with trusted classmates and approved
scenes.

For custom training, choose **Upload a CSV** and a linear classifier or small
neural network. The CSV needs 20–5,000 rows, 1–32 numeric features, a final
`label` column and 2–10 classes, with at least two examples per class. Use the
sample CSV linked in the dashboard. The result includes evaluation accuracy
and a JSON download with feature names, class labels, normalization values,
and trained parameters. This service runs the bundled classifier code.
Assigned providers receive the input files. Use public or approved data.
