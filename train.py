"""Fixed GPU workload used by InterCompute workers."""
import argparse
import gzip
import json
import os
import struct
import sys
import time
import urllib.request
from pathlib import Path

DATASET = "https://ossci-datasets.s3.amazonaws.com/mnist/"
FILES = (
    "train-images-idx3-ubyte.gz", "train-labels-idx1-ubyte.gz",
    "t10k-images-idx3-ubyte.gz", "t10k-labels-idx1-ubyte.gz",
)
DATA = Path(os.environ.get("INTERCOMPUTE_DATASET", "data/mnist"))


def prepare():
    DATA.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        destination = DATA / name
        if not destination.exists() or destination.stat().st_size == 0:
            with urllib.request.urlopen(DATASET + name, timeout=30) as response:
                content = response.read(20_000_001)
            if not content:
                raise ValueError(f"Downloaded MNIST archive {name} is empty")
            if len(content) > 20_000_000:
                raise ValueError(f"MNIST archive {name} exceeds size limit")
            temporary = destination.with_suffix(".tmp")
            try:
                temporary.write_bytes(content)
                temporary.replace(destination)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise


def train(rate, epochs, checkpoint_dir=None, resume=False):
    import torch
    from torch import nn

    if not torch.cuda.is_available():
        raise RuntimeError("A CUDA GPU is required")
    torch.manual_seed(42)
    torch.backends.cudnn.benchmark = False
    device = torch.device("cuda")

    def load(name, limit):
        with gzip.open(DATA / name, "rb") as source:
            magic, count = struct.unpack(">II", source.read(8))
            if magic == 2051:
                height, width = struct.unpack(">II", source.read(8))
                if (height, width) != (28, 28):
                    raise ValueError("Unexpected MNIST image dimensions")
                values = source.read(min(count, limit) * 784)
                return torch.frombuffer(bytearray(values), dtype=torch.uint8).reshape(-1, 1, 28, 28)
            if magic == 2049:
                return torch.frombuffer(bytearray(source.read(min(count, limit))), dtype=torch.uint8)
            raise ValueError("Unexpected MNIST archive")

    started = time.monotonic()
    train_x, train_y, val_x, val_y = (
        load(name, limit).to(device) for name, limit in zip(FILES, (48_000, 48_000, 5_000, 5_000))
    )
    def build_model():
        torch.manual_seed(42)
        net = nn.Sequential(
            nn.Conv2d(1, 32, 3, padding=1), nn.ReLU(), nn.MaxPool2d(2),
            nn.Conv2d(32, 64, 3, padding=1), nn.ReLU(), nn.MaxPool2d(2),
            nn.Flatten(), nn.Linear(64 * 7 * 7, 128), nn.ReLU(), nn.Linear(128, 10),
        ).to(device)
        opt = torch.optim.Adam(net.parameters(), lr=rate)
        return net, opt

    model, optimizer = build_model()
    start_epoch = 0
    ckpt_path = Path(checkpoint_dir) / "checkpoint.pt" if checkpoint_dir else None
    if resume and ckpt_path and ckpt_path.is_file():
        try:
            state = torch.load(ckpt_path, map_location=device, weights_only=True)
            if not isinstance(state, dict) or "model" not in state or "optimizer" not in state:
                raise ValueError("Invalid checkpoint structure")
            loaded_epoch = int(state.get("epoch", 0))
            if loaded_epoch < 0:
                raise ValueError(f"Invalid checkpoint epoch: {loaded_epoch}")
            model.load_state_dict(state["model"])
            optimizer.load_state_dict(state["optimizer"])
            start_epoch = loaded_epoch
        except Exception as exc:
            print(
                f"Warning: failed to load checkpoint {ckpt_path} ({exc}); starting from epoch 0",
                file=sys.stderr,
                flush=True,
            )
            model, optimizer = build_model()
            start_epoch = 0
    for epoch in range(start_epoch + 1, epochs + 1):
        for indices in torch.randperm(len(train_y), device=device).split(128):
            optimizer.zero_grad(set_to_none=True)
            logits = model(train_x[indices].float() / 255)
            loss = nn.functional.cross_entropy(logits, train_y[indices].long())
            loss.backward()
            optimizer.step()
        if ckpt_path:
            ckpt_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = ckpt_path.with_suffix(".tmp")
            try:
                torch.save(
                    {"epoch": epoch, "model": model.state_dict(), "optimizer": optimizer.state_dict()},
                    tmp_path,
                    _use_new_zipfile_serialization=True,
                )
                tmp_path.replace(ckpt_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            print(json.dumps({"event": "checkpoint", "epoch": epoch, "total_epochs": epochs}), flush=True)
    model.eval()
    with torch.inference_mode():
        correct = sum(
            (model(images.float() / 255).argmax(1) == labels).sum()
            for images, labels in zip(val_x.split(128), val_y.split(128))
        )
        accuracy = correct.item() / len(val_y)
    print(json.dumps({"accuracy": accuracy, "seconds": round(time.monotonic() - started, 4)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--rate", type=float, choices=(0.0001, 0.0003, 0.001, 0.003, 0.01, 0.03))
    parser.add_argument("--epochs", type=int, choices=range(1, 6))
    parser.add_argument("--checkpoint-dir")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.prepare:
        prepare()
    elif args.rate is not None and args.epochs is not None:
        train(args.rate, args.epochs, checkpoint_dir=args.checkpoint_dir, resume=args.resume)
    else:
        parser.error("Provide --prepare or both --rate and --epochs")
