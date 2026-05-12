#!/usr/bin/env python3
"""Assess whether stitched TIFFs likely need mosaic intensity correction.

This is intended as a pipeline gate: run it on a few representative stitched
TIFF slices before deciding whether to run mosaic correction for the full set.
"""

import argparse
from pathlib import Path

import numpy as np

from build_mosaic_correction_model import compute_stack_profiles
from correct_mosaic_tif import correction_factor


def read_list(path):
    with open(path, "r", encoding="utf-8") as f:
        return [Path(line.strip()) for line in f if line.strip()]


def robust_range(values):
    return float(np.percentile(values, 5)), float(np.percentile(values, 95))


def factor_score(factor):
    p05, p95 = robust_range(factor)
    return max(abs(1.0 - p05), abs(p95 - 1.0)), p05, p95


def profile_residual_score(profile, smooth):
    valid = smooth > 0
    if not np.any(valid):
        return 0.0
    residual = np.abs(profile[valid] - smooth[valid]) / np.maximum(smooth[valid], 1e-6)
    return float(np.percentile(residual, 95))


def periodic_seam_score(profile, smooth, step, window):
    if step <= 0:
        return 0.0, 0
    n = profile.shape[0]
    values = []
    for center in range(step, n, step):
        lo = max(0, center - window)
        hi = min(n, center + window + 1)
        if hi <= lo:
            continue
        ref = smooth[lo:hi]
        valid = ref > 0
        if not np.any(valid):
            continue
        vals = np.abs(profile[lo:hi][valid] - ref[valid]) / np.maximum(ref[valid], 1e-6)
        values.append(float(np.median(vals)))
    if not values:
        return 0.0, 0
    return float(np.percentile(values, 95)), len(values)


def verdict(score, residual, seam, factor_threshold, residual_threshold, seam_threshold):
    needed = (
        score >= factor_threshold
        or residual >= residual_threshold
        or seam >= seam_threshold
    )
    return "YES" if needed else "NO"


def main():
    ap = argparse.ArgumentParser(description="Assess whether mosaic correction is likely needed.")
    ap.add_argument("tifs", nargs="*", help="Representative stitched TIFF files")
    ap.add_argument("--list", default="", help="Text file with one stitched TIFF path per line")
    ap.add_argument("--sigma_y", type=float, default=454.0)
    ap.add_argument("--sigma_x", type=float, default=454.0)
    ap.add_argument("--chunk_rows", type=int, default=256)
    ap.add_argument("--min_factor", type=float, default=0.5)
    ap.add_argument("--max_factor", type=float, default=2.0)
    ap.add_argument("--include_zero", action="store_true")
    ap.add_argument("--eps_mode", choices=("max", "percentile"), default="max")
    ap.add_argument("--normalize_factor", action="store_true")
    ap.add_argument("--tile_step_x", type=int, default=2312,
                    help="Expected grid period in X pixels; set 0 to disable seam score")
    ap.add_argument("--tile_step_y", type=int, default=2312,
                    help="Expected grid period in Y pixels; set 0 to disable seam score")
    ap.add_argument("--seam_window", type=int, default=8)
    ap.add_argument("--factor_threshold", type=float, default=0.20,
                    help="Flag if robust correction factor differs from 1 by this much")
    ap.add_argument("--residual_threshold", type=float, default=0.15,
                    help="Flag if profile-vs-smooth residual is this high")
    ap.add_argument("--seam_threshold", type=float, default=0.12,
                    help="Flag if periodic seam residual is this high")
    args = ap.parse_args()

    paths = [Path(p) for p in args.tifs]
    if args.list:
        paths.extend(read_list(args.list))
    paths = [p for p in paths if str(p)]
    if not paths:
        ap.error("provide TIFF files or --list")

    row_profile, col_profile, _row_count, _col_count, shape = compute_stack_profiles(
        paths,
        args.chunk_rows,
        ignore_zero=(not args.include_zero),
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

    row_score, row_p05, row_p95 = factor_score(row_factor)
    col_score, col_p05, col_p95 = factor_score(col_factor)
    row_residual = profile_residual_score(row_profile, row_smooth)
    col_residual = profile_residual_score(col_profile, col_smooth)
    y_seam, y_seams = periodic_seam_score(row_profile, row_smooth, args.tile_step_y, args.seam_window)
    x_seam, x_seams = periodic_seam_score(col_profile, col_smooth, args.tile_step_x, args.seam_window)
    max_factor_score = max(row_score, col_score)
    max_residual = max(row_residual, col_residual)
    max_seam = max(y_seam, x_seam)

    print("INPUT tifs={} shape={}".format(len(paths), shape))
    print("PROFILE row_factor_p05_p95={:.4f}..{:.4f} score={:.4f}".format(row_p05, row_p95, row_score))
    print("PROFILE col_factor_p05_p95={:.4f}..{:.4f} score={:.4f}".format(col_p05, col_p95, col_score))
    print("RESIDUAL row_p95={:.4f} col_p95={:.4f}".format(row_residual, col_residual))
    print("SEAM y_p95={:.4f} seams={} x_p95={:.4f} seams={}".format(y_seam, y_seams, x_seam, x_seams))
    print("THRESHOLDS factor={:.4f} residual={:.4f} seam={:.4f}".format(
        args.factor_threshold,
        args.residual_threshold,
        args.seam_threshold,
    ))
    print("MOSAIC_CORRECTION_RECOMMENDED={}".format(
        verdict(
            max_factor_score,
            max_residual,
            max_seam,
            args.factor_threshold,
            args.residual_threshold,
            args.seam_threshold,
        )
    ))


if __name__ == "__main__":
    main()
