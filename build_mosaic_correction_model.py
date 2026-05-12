#!/usr/bin/env python3
"""Build row/column mosaic correction factors from a stack of stitched TIFFs."""

import argparse
from pathlib import Path

import numpy as np
import tifffile as tiff

from correct_mosaic_tif import correction_factor


def read_list(path):
    with open(path, "r", encoding="utf-8") as f:
        return [Path(line.strip()) for line in f if line.strip()]


def compute_stack_profiles(paths, chunk_rows, ignore_zero):
    if not paths:
        raise ValueError("No TIFF paths provided")

    first = tiff.memmap(str(paths[0]))
    if first.ndim != 2:
        raise ValueError("Expected 2D TIFF, got {} for {}".format(first.shape, paths[0]))
    height, width = first.shape

    row_sum = np.zeros(height, dtype=np.float64)
    row_count = np.zeros(height, dtype=np.float64)
    col_sum = np.zeros(width, dtype=np.float64)
    col_count = np.zeros(width, dtype=np.float64)

    for idx, path in enumerate(paths, 1):
        arr = tiff.memmap(str(path))
        if arr.shape != (height, width):
            raise ValueError("Shape mismatch for {}: {} vs {}".format(path, arr.shape, (height, width)))
        print("PROFILE {}/{} {}".format(idx, len(paths), path), flush=True)

        for y0 in range(0, height, chunk_rows):
            y1 = min(height, y0 + chunk_rows)
            block = np.asarray(arr[y0:y1])
            if ignore_zero:
                mask = block != 0
                row_sum[y0:y1] += np.where(mask, block, 0).sum(axis=1, dtype=np.float64)
                row_count[y0:y1] += mask.sum(axis=1, dtype=np.float64)
                col_sum += np.where(mask, block, 0).sum(axis=0, dtype=np.float64)
                col_count += mask.sum(axis=0, dtype=np.float64)
            else:
                row_sum[y0:y1] += block.sum(axis=1, dtype=np.float64)
                row_count[y0:y1] += width
                col_sum += block.sum(axis=0, dtype=np.float64)
                col_count += (y1 - y0)

    row_profile = np.divide(row_sum, row_count, out=np.zeros_like(row_sum), where=row_count > 0)
    col_profile = np.divide(col_sum, col_count, out=np.zeros_like(col_sum), where=col_count > 0)
    return row_profile, col_profile, row_count, col_count, (height, width)


def main():
    ap = argparse.ArgumentParser(description="Build mosaic correction model from multiple stitched TIFF slices.")
    ap.add_argument("--list", required=True, help="Text file with one stitched TIFF path per line")
    ap.add_argument("--out", required=True, help="Output .npz correction model")
    ap.add_argument("--sigma_y", type=float, default=454.0)
    ap.add_argument("--sigma_x", type=float, default=454.0)
    ap.add_argument("--chunk_rows", type=int, default=256)
    ap.add_argument("--min_factor", type=float, default=0.5)
    ap.add_argument("--max_factor", type=float, default=2.0)
    ap.add_argument("--include_zero", action="store_true")
    ap.add_argument("--eps_mode", choices=("max", "percentile"), default="max",
                    help="Denominator stabilizer. max matches the reference notebook.")
    ap.add_argument("--normalize_factor", action="store_true",
                    help="Normalize each correction factor to mean 1. Reference notebook does not do this.")
    args = ap.parse_args()

    paths = read_list(args.list)
    row_profile, col_profile, row_count, col_count, shape = compute_stack_profiles(
        paths, args.chunk_rows, ignore_zero=(not args.include_zero)
    )
    row_factor, row_smooth = correction_factor(
        row_profile,
        args.sigma_y,
        args.min_factor,
        args.max_factor,
        eps_mode=args.eps_mode,
        normalize=args.normalize_factor,
    )
    col_factor, col_smooth = correction_factor(
        col_profile,
        args.sigma_x,
        args.min_factor,
        args.max_factor,
        eps_mode=args.eps_mode,
        normalize=args.normalize_factor,
    )

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out,
        row_profile=row_profile,
        col_profile=col_profile,
        row_smooth=row_smooth,
        col_smooth=col_smooth,
        row_factor=row_factor,
        col_factor=col_factor,
        row_count=row_count,
        col_count=col_count,
        shape=np.array(shape, dtype=np.int64),
        input_count=np.array([len(paths)], dtype=np.int64),
        eps_mode=np.array([args.eps_mode]),
        normalize_factor=np.array([int(args.normalize_factor)], dtype=np.int64),
    )

    print("DONE model: {}".format(out))
    print("Input TIFFs : {}".format(len(paths)))
    print("Shape       : {}".format(shape))
    print("Row factor  : {:.4f}..{:.4f}".format(float(row_factor.min()), float(row_factor.max())))
    print("Col factor  : {:.4f}..{:.4f}".format(float(col_factor.min()), float(col_factor.max())))


if __name__ == "__main__":
    main()
