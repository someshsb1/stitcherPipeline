#!/usr/bin/env python3
"""Apply row/column mosaic intensity correction to a stitched TIFF.

The correction follows the supplied mosaic-correction note for a 2D stitched
slice: compute average intensity profiles along Y and X, smooth those profiles,
then multiply the image by the product of smooth/observed correction factors.
"""

import argparse
import math
import os
from pathlib import Path

import numpy as np
import tifffile as tiff


def gaussian_kernel1d(sigma, radius=None):
    if sigma <= 0:
        return np.array([1.0], dtype=np.float64)
    if radius is None:
        radius = max(1, int(math.ceil(3.0 * sigma)))
    x = np.arange(-radius, radius + 1, dtype=np.float64)
    kernel = np.exp(-(x * x) / (2.0 * sigma * sigma))
    kernel /= kernel.sum()
    return kernel


def smooth_profile(profile, sigma):
    kernel = gaussian_kernel1d(sigma)
    pad = len(kernel) // 2
    if pad == 0:
        return profile.astype(np.float64, copy=True)
    padded = np.pad(profile.astype(np.float64), pad, mode="reflect")
    return np.convolve(padded, kernel, mode="valid")


def as_2d_image(path):
    arr = tiff.memmap(str(path))
    if arr.ndim != 2:
        raise ValueError("Expected a 2D stitched TIFF, got shape {}".format(arr.shape))
    return arr


def compute_profiles(arr, chunk_rows, ignore_zero):
    height, width = arr.shape
    row_sum = np.zeros(height, dtype=np.float64)
    row_count = np.zeros(height, dtype=np.float64)
    col_sum = np.zeros(width, dtype=np.float64)
    col_count = np.zeros(width, dtype=np.float64)

    for y0 in range(0, height, chunk_rows):
        y1 = min(height, y0 + chunk_rows)
        block = np.asarray(arr[y0:y1])
        if ignore_zero:
            mask = block != 0
            row_sum[y0:y1] = np.where(mask, block, 0).sum(axis=1, dtype=np.float64)
            row_count[y0:y1] = mask.sum(axis=1, dtype=np.float64)
            col_sum += np.where(mask, block, 0).sum(axis=0, dtype=np.float64)
            col_count += mask.sum(axis=0, dtype=np.float64)
        else:
            row_sum[y0:y1] = block.sum(axis=1, dtype=np.float64)
            row_count[y0:y1] = width
            col_sum += block.sum(axis=0, dtype=np.float64)
            col_count += (y1 - y0)

    row_profile = np.divide(row_sum, row_count, out=np.zeros_like(row_sum), where=row_count > 0)
    col_profile = np.divide(col_sum, col_count, out=np.zeros_like(col_sum), where=col_count > 0)
    return row_profile, col_profile, row_count, col_count


def fill_empty_profile_bins(profile):
    valid = profile > 0
    if valid.all():
        return profile
    if not valid.any():
        raise ValueError("Profile has no positive bins; cannot build correction")
    idx = np.arange(profile.size)
    filled = profile.copy()
    filled[~valid] = np.interp(idx[~valid], idx[valid], profile[valid])
    return filled


def correction_factor(profile, sigma, min_factor, max_factor, eps_mode="max", normalize=False):
    observed = fill_empty_profile_bins(profile.astype(np.float64))
    smoothed = smooth_profile(observed, sigma)
    if eps_mode == "percentile":
        eps = max(float(np.percentile(observed[observed > 0], 1)) * 1e-3, 1e-6)
    else:
        eps = max(float(np.max(observed)) * 1e-3, 1e-6)
    factor = smoothed / np.maximum(observed, eps)
    if normalize:
        factor /= np.mean(factor)
    factor = np.clip(factor, min_factor, max_factor)
    return factor, smoothed


def dtype_limits(dtype):
    if np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        return info.min, info.max
    return None, None


def apply_correction(arr, out_path, row_factor, col_factor, chunk_rows, bigtiff):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out = tiff.memmap(str(out_path), shape=arr.shape, dtype=arr.dtype, bigtiff=bigtiff)
    lo, hi = dtype_limits(arr.dtype)

    height = arr.shape[0]
    for y0 in range(0, height, chunk_rows):
        y1 = min(height, y0 + chunk_rows)
        block = np.asarray(arr[y0:y1]).astype(np.float32, copy=False)
        corrected = block * row_factor[y0:y1, None].astype(np.float32) * col_factor[None, :].astype(np.float32)
        if hi is not None:
            corrected = np.rint(corrected).clip(lo, hi).astype(arr.dtype)
        else:
            corrected = corrected.astype(arr.dtype, copy=False)
        out[y0:y1] = corrected
    out.flush()


def main():
    ap = argparse.ArgumentParser(description="Correct row/column mosaic intensity profiles in a stitched TIFF.")
    ap.add_argument("input_tif")
    ap.add_argument("output_tif")
    ap.add_argument("--sigma_y", type=float, default=454.0, help="Gaussian smoothing sigma for row profile")
    ap.add_argument("--sigma_x", type=float, default=454.0, help="Gaussian smoothing sigma for column profile")
    ap.add_argument("--chunk_rows", type=int, default=256)
    ap.add_argument("--min_factor", type=float, default=0.5)
    ap.add_argument("--max_factor", type=float, default=2.0)
    ap.add_argument("--include_zero", action="store_true", help="Include zero-valued background pixels in profiles")
    ap.add_argument("--eps_mode", choices=("max", "percentile"), default="max",
                    help="Denominator stabilizer. max matches the reference notebook.")
    ap.add_argument("--normalize_factor", action="store_true",
                    help="Normalize each correction factor to mean 1. Reference notebook does not do this.")
    ap.add_argument("--profiles_out", default="", help="Optional .npz path for profiles/factors")
    ap.add_argument("--profiles_in", default="", help="Optional .npz containing row_factor/col_factor to apply")
    ap.add_argument("--bigtiff", action="store_true", help="Force BigTIFF output")
    args = ap.parse_args()

    in_path = Path(args.input_tif)
    out_path = Path(args.output_tif)
    arr = as_2d_image(in_path)
    bigtiff = args.bigtiff or (arr.size * arr.dtype.itemsize > 3.5 * 1024**3)

    print("Input        : {}".format(in_path))
    print("Output       : {}".format(out_path))
    print("Shape/dtype  : {} {}".format(arr.shape, arr.dtype))
    print("Sigma y/x    : {} / {}".format(args.sigma_y, args.sigma_x))
    print("Ignore zeros : {}".format(not args.include_zero))
    print("Chunk rows   : {}".format(args.chunk_rows))

    if args.profiles_in:
        model = np.load(args.profiles_in)
        row_factor = model["row_factor"].astype(np.float64)
        col_factor = model["col_factor"].astype(np.float64)
        if row_factor.shape[0] != arr.shape[0] or col_factor.shape[0] != arr.shape[1]:
            raise ValueError(
                "Profile shape mismatch: row_factor={} col_factor={} image={}".format(
                    row_factor.shape, col_factor.shape, arr.shape
                )
            )
        row_profile = model["row_profile"] if "row_profile" in model else np.array([])
        col_profile = model["col_profile"] if "col_profile" in model else np.array([])
        row_smooth = model["row_smooth"] if "row_smooth" in model else np.array([])
        col_smooth = model["col_smooth"] if "col_smooth" in model else np.array([])
        row_count = model["row_count"] if "row_count" in model else np.array([])
        col_count = model["col_count"] if "col_count" in model else np.array([])
        print("Profiles in  : {}".format(args.profiles_in))
    else:
        row_profile, col_profile, row_count, col_count = compute_profiles(
            arr, args.chunk_rows, ignore_zero=(not args.include_zero)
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

    print("Row factor   : {:.4f}..{:.4f}".format(float(row_factor.min()), float(row_factor.max())))
    print("Col factor   : {:.4f}..{:.4f}".format(float(col_factor.min()), float(col_factor.max())))

    if args.profiles_out:
        np.savez_compressed(
            args.profiles_out,
            row_profile=row_profile,
            col_profile=col_profile,
            row_smooth=row_smooth,
            col_smooth=col_smooth,
            row_factor=row_factor,
            col_factor=col_factor,
            row_count=row_count,
            col_count=col_count,
        )
        print("Profiles     : {}".format(args.profiles_out))

    tmp_out_path = out_path.with_name(out_path.name + ".tmp")
    if tmp_out_path.exists():
        tmp_out_path.unlink()
    try:
        apply_correction(arr, tmp_out_path, row_factor, col_factor, args.chunk_rows, bigtiff=bigtiff)
        os.replace(tmp_out_path, out_path)
    except Exception:
        if tmp_out_path.exists():
            tmp_out_path.unlink()
        raise
    print("DONE corrected TIFF: {}".format(out_path))


if __name__ == "__main__":
    main()
