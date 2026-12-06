# Host InterCompute

The public renter website and provider downloads use Vercel and GitHub Releases.
The coordinator runs on a persistent Linux host. It keeps the SQLite database
and accepts native GPU worker connections directly over HTTPS. The coordinator
itself can run on a CPU-only server.

## Start the coordinator

Build the image and mount a persistent volume. Configure renter accounts and
per-provider tokens in a private environment file on the host.

```bash
docker build -f Dockerfile.coordinator -t intercompute-coordinator .
docker volume create intercompute-data
docker run -d --restart unless-stopped --name intercompute-coordinator \
  --env-file /secure/path/coordinator.env \
  -p 127.0.0.1:8000:8000 -v intercompute-data:/data \
  intercompute-coordinator
```

Example environment file, with placeholders to replace:

```text
INTERCOMPUTE_RENTERS={"student":"replace-with-a-generated-password"}
INTERCOMPUTE_WORKERS={"laptop-a":"replace-with-a-generated-token"}
INTERCOMPUTE_REQUIRE_ATTESTATION=1
INTERCOMPUTE_AUDIT_RENTER=
```

Give the coordinator a public HTTPS origin using your host's TLS ingress or a
reverse proxy. Forward requests to port 8000 and allow request bodies up to
at least 17 MiB for training checkpoints. Do not cache authenticated responses.
Back up the volume. Give providers the origin and their individual tokens.

## Deploy the website

Import the GitHub repo into Vercel, select the deployment branch or merge it into
your production branch, and leave the root directory at the repository root.
Set `INTERCOMPUTE_COORDINATOR_URL` to the coordinator's HTTPS origin, with no API
path, and deploy. The public home page and downloads are static. Dashboard requests
use same-origin rewrites. Providers connect to the coordinator origin directly.
Without a configured origin, the dashboard route shows a setup message.

## Provider downloads

The binaries are for x64 Windows and Linux. They include the launcher, Python
runtime, and workload scripts. The NVIDIA driver and Blender are installed on
the provider computer. The downloads are unsigned.

On Windows, run the EXE. It opens the provider dashboard on the local laptop. On Linux, grant execute permission first:

```bash
chmod +x InterCompute-Provider-Linux-x64
./InterCompute-Provider-Linux-x64
```

Enter the operator's coordinator HTTPS address and token in the provider dashboard. If Blender is installed
in a custom location, supply its full path. The worker stays connected while
the console is running. Use Stop worker or close the provider console with Ctrl+C.

For ML, first install CUDA-enabled PyTorch in a local virtual environment.
Set `INTERCOMPUTE_PYTHON` to that environment's absolute Python executable path
and `INTERCOMPUTE_DATASET` to an absolute writable dataset directory. Run the
provider binary with `--prepare-ml` once, then run it from the same environment.
With an installed Blender executable, the worker can offer both services.

The GitHub Actions provider workflow builds both binaries and runs their
`--help` smoke checks. The portal links to the versioned `provider-v0.2.0`
release. Update the asset links when publishing a new provider version.
