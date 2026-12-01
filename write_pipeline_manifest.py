#!/usr/bin/env python3
"""Write a small JSON manifest for a pipeline run."""

import argparse
import json
import os
import platform
import re
import time
from pathlib import Path


KEY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def parse_config(path):
    values = {}
    if not path:
        return values
    p = Path(path)
    if not p.exists():
        return values
    for line in p.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = KEY_RE.match(stripped)
        if not match:
            continue
        key, value = match.groups()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def main():
    ap = argparse.ArgumentParser(description="Write pipeline manifest JSON.")
    ap.add_argument("--out", required=True)
    ap.add_argument("--config", default="")
    ap.add_argument("--status", required=True)
    ap.add_argument("--exit_code", type=int, required=True)
    ap.add_argument("--started_at", default="")
    ap.add_argument("--finished_at", default="")
    ap.add_argument("--log", default="")
    args = ap.parse_args()

    keys = [
        "GROUP", "CH", "DATASET_XML", "INPUT_ROOT", "OUT_ROOT", "LOG_ROOT",
        "Z_START", "Z_END", "ENABLE_IMAGE_STITCH", "MOSAIC_MODE",
        "ENABLE_SWC_STITCH", "ENABLE_VALIDATE", "MOSAIC_OUT_ROOT",
        "MOSAIC_MODEL_NPZ", "SWC_INPUT_DIR", "SWC_SLICE_DIR",
    ]
    env = {k: os.environ.get(k, "") for k in keys if os.environ.get(k, "") != ""}

    data = {
        "status": args.status,
        "exit_code": args.exit_code,
        "started_at": args.started_at,
        "finished_at": args.finished_at or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "config_path": str(Path(args.config).resolve()) if args.config else "",
        "log_path": args.log,
        "host": platform.node(),
        "user": os.environ.get("USER", ""),
        "python": platform.python_version(),
        "config_values": parse_config(args.config),
        "environment": env,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Manifest written: {out}")


if __name__ == "__main__":
    main()
