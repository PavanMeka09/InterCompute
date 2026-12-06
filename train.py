"""Fixed GPU workload used by InterCompute workers."""
import argparse
import csv
import io
import math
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


def read_tabular(raw):
    """Read a small numeric classification dataset with a final label column."""
    try:
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True))
        names, records = rows[0], rows[1:]
        if (not 2 <= len(names) <= 33 or names[-1] != "label"
                or len(set(names)) != len(names)
                or any(not 1 <= len(name) <= 64 or not name.isprintable() for name in names)
                or not 20 <= len(records) <= 5000):
            raise ValueError()
        features, labels = [], []
        for row in records:
            if len(row) != len(names) or not 1 <= len(row[-1]) <= 64 or not row[-1].isprintable():
                raise ValueError()
            values = [float(cell) for cell in row[:-1]]
            if not all(math.isfinite(value) and abs(value) <= 1e9 for value in values):
                raise ValueError()
            features.append(values)
            labels.append(row[-1])
        classes = sorted(set(labels))
        if not 2 <= len(classes) <= 10 or any(labels.count(label) < 2 for label in classes):
            raise ValueError()
        return names[:-1], features, labels, classes
    except (ValueError, IndexError, csv.Error) as error:
        raise ValueError(
            "Use a UTF-8 CSV with 20–5,000 rows, 1–32 numeric columns, and a final label column. "
            "Include 2–10 classes and at least two examples of each."
        ) from error


def tabular_tensors(torch, path, device):
    names, features, labels, classes = read_tabular(Path(path).read_bytes())
    x = torch.tensor(features, dtype=torch.float32, device=device)
    by_label = {label: index for index, label in enumerate(classes)}
    y = torch.tensor([by_label[label] for label in labels], device=device)
    train_indices, val_indices = [], []
    for index in range(len(classes)):
        matches = (y == index).nonzero().flatten()
        matches = matches[torch.randperm(len(matches), device=device)]
        split = max(1, len(matches) // 5)
        val_indices.append(matches[:split])
        train_indices.append(matches[split:])
    train_indices, val_indices = torch.cat(train_indices), torch.cat(val_indices)
    mean = x[train_indices].mean(0)
    scale = x[train_indices].std(0, unbiased=False).clamp_min(1e-6)
    x = (x - mean) / scale
    metadata = {"features": names, "classes": classes, "mean": mean.tolist(), "scale": scale.tolist()}
    return (x[train_indices], y[train_indices], x[val_indices], y[val_indices]), metadata


def train(rate, epochs, checkpoint_dir=None, resume=False, dataset=None, architecture="linear"):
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
    if dataset is None:
        train_x, train_y, val_x, val_y = (
            load(name, limit).to(device) for name, limit in zip(FILES, (48_000, 48_000, 5_000, 5_000))
        )
    else:
        (train_x, train_y, val_x, val_y), metadata = tabular_tensors(torch, dataset, device)

    def inputs(values):
        return values.float() / 255 if dataset is None else values

    def build_model():
        torch.manual_seed(42)
        if dataset is None:
            net = nn.Sequential(
                nn.Conv2d(1, 32, 3, padding=1), nn.ReLU(), nn.MaxPool2d(2),
                nn.Conv2d(32, 64, 3, padding=1), nn.ReLU(), nn.MaxPool2d(2),
                nn.Flatten(), nn.Linear(64 * 7 * 7, 128), nn.ReLU(), nn.Linear(128, 10),
            )
        elif architecture == "mlp":
            net = nn.Sequential(nn.Linear(train_x.shape[1], 16), nn.ReLU(),
                                nn.Linear(16, len(metadata["classes"])))
        else:
            net = nn.Linear(train_x.shape[1], len(metadata["classes"]))
        net = net.to(device)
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
            logits = model(inputs(train_x[indices]))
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
            (model(inputs(images)).argmax(1) == labels).sum()
            for images, labels in zip(val_x.split(128), val_y.split(128))
        )
        accuracy = correct.item() / len(val_y)
    result = {"accuracy": accuracy, "seconds": max(round(time.monotonic() - started, 4), 0.0001)}
    if dataset is not None:
        result["model"] = {
            "architecture": architecture, **metadata,
            "parameters": {name: value.tolist() for name, value in model.state_dict().items()},
        }
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--rate", type=float, choices=(0.0001, 0.0003, 0.001, 0.003, 0.01, 0.03))
    parser.add_argument("--epochs", type=int, choices=range(1, 6))
    parser.add_argument("--checkpoint-dir")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dataset")
    parser.add_argument("--model", choices=("linear", "mlp"), default="linear")
    args = parser.parse_args()
    if args.prepare:
        prepare()
    elif args.rate is not None and args.epochs is not None:
        train(args.rate, args.epochs, checkpoint_dir=args.checkpoint_dir, resume=args.resume,
              dataset=args.dataset, architecture=args.model)
    else:
        parser.error("Provide --prepare or both --rate and --epochs")
