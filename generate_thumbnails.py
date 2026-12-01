#!/usr/bin/env python3
"""
High-Performance Parallel Thumbnail Generator for Stitched Volumes.

Extracts downsampled resolution levels directly from wavelet JPEG2000 codestreams
using `kdu_expand -reduce <N>`, applies dynamic 16-bit percentile contrast stretching,
and outputs optimized, high-definition JPEG thumbnails.

Usage:
  python3 generate_thumbnails.py [OPTIONS]
"""

import argparse
import glob
import multiprocessing as mp
import os
import re
import shutil
import subprocess
import sys
import time

try:
    import cv2
    import numpy as np
except ImportError as e:
    sys.exit("Error: Required imaging packages missing: {}".format(e))


def process_slice_thumbnail(args_tuple):
    jp2_path, out_jpg_path, reduce_level, quality, gamma, overwrite = args_tuple
    slice_name = os.path.basename(out_jpg_path)

    if os.path.isfile(out_jpg_path) and not overwrite:
        if os.path.getsize(out_jpg_path) > 1000:
            return True, slice_name, "skipped (already exists)"

    pid = os.getpid()
    stem = os.path.splitext(os.path.basename(jp2_path))[0]
    tmp_tif = f"/tmp/_thumb_{pid}_{stem}.tif"
    tmp_jpg = f"/tmp/_thumb_{pid}_{stem}.jpg"

    try:
        # 1. Fast decode downsampled wavelet level via Kakadu
        cmd = [
            "kdu_expand",
            "-i", jp2_path,
            "-o", tmp_tif,
            "-reduce", str(reduce_level),
            "-num_threads", "2",
        ]
        subprocess.check_call(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # 2. Load decoded 16-bit slice
        img = cv2.imread(tmp_tif, cv2.IMREAD_UNCHANGED)
        if img is None:
            return False, slice_name, "failed to decode image from kdu_expand"

        # 3. Dynamic contrast stretch (16-bit -> 8-bit)
        if img.dtype == np.uint16:
            img_f = img.astype(np.float32)
            nonzero = img_f[img_f > 0]
            if len(nonzero) > 500:
                p99_8 = float(np.percentile(nonzero, 99.8))
                p_max = max(p99_8, 100.0)
            else:
                p_max = max(float(img_f.max()), 1.0)

            norm = np.clip(img_f / p_max, 0.0, 1.0)
            if gamma != 1.0:
                norm = np.power(norm, gamma)
            u8 = (norm * 255.0).astype(np.uint8)
        elif img.dtype == np.uint8:
            u8 = img
        else:
            u8 = cv2.normalize(img, None, 0, 255, cv2.NORM_MINMAX, dtype=cv2.CV_8U)

        # 4. Write JPEG with high quality and optimization
        os.makedirs(os.path.dirname(out_jpg_path), exist_ok=True)
        cv2.imwrite(tmp_jpg, u8, [cv2.IMWRITE_JPEG_QUALITY, quality, cv2.IMWRITE_JPEG_OPTIMIZE, 1])
        shutil.move(tmp_jpg, out_jpg_path)
        return True, slice_name, f"ok ({u8.shape[1]}x{u8.shape[0]}, {os.path.getsize(out_jpg_path)//1024} KB)"

    except Exception as e:
        return False, slice_name, str(e)
    finally:
        if os.path.exists(tmp_tif):
            try:
                os.remove(tmp_tif)
            except Exception:
                pass
        if os.path.exists(tmp_jpg):
            try:
                os.remove(tmp_jpg)
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description="Generate JPEG thumbnails from stitched JP2 volume")
    ap.add_argument("--input_dir", default="/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/mosaic_corrected/mouse_1k/JP2",
                    help="Path to input JP2 directory")
    ap.add_argument("--output_dir", default="/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/mosaic_corrected/mouse_1k/JPG",
                    help="Path to output JPG directory")
    ap.add_argument("--reduce", type=int, default=5,
                    help="Kakadu wavelet reduction level (default: 5 = 1/32 scale, ~1600px)")
    ap.add_argument("--quality", type=int, default=92,
                    help="JPEG quality 1-100 (default: 92)")
    ap.add_argument("--gamma", type=float, default=0.85,
                    help="Gamma contrast enhancement (default: 0.85)")
    ap.add_argument("--jobs", type=int, default=8,
                    help="Number of parallel worker processes (default: 8)")
    ap.add_argument("--overwrite", action="store_true",
                    help="Overwrite existing thumbnails")
    args = ap.parse_args()

    if not os.path.isdir(args.input_dir):
        sys.exit(f"Error: Input directory not found: {args.input_dir}")

    os.makedirs(args.output_dir, exist_ok=True)

    # Find all JP2 files and sort by slice index
    jp2_files = sorted(glob.glob(os.path.join(args.input_dir, "*_stitched.jp2")))
    if not jp2_files:
        jp2_files = sorted(glob.glob(os.path.join(args.input_dir, "*.jp2")))

    if not jp2_files:
        sys.exit(f"Error: No JP2 files found in: {args.input_dir}")

    print("=" * 65)
    print("  STITCHED VOLUME JPEG THUMBNAIL GENERATOR")
    print(f"  Input Directory   : {args.input_dir}")
    print(f"  Output Directory  : {args.output_dir}")
    print(f"  Total Slices      : {len(jp2_files)}")
    print(f"  Reduction Level   : {args.reduce} (approx 1/{2**args.reduce} resolution)")
    print(f"  Parallel Workers  : {args.jobs}")
    print(f"  Gamma / Quality   : {args.gamma} / {args.quality}")
    print("=" * 65)

    tasks = []
    for jp2 in jp2_files:
        base = os.path.basename(jp2)
        out_name = os.path.splitext(base)[0] + ".jpg"
        out_jpg = os.path.join(args.output_dir, out_name)
        tasks.append((jp2, out_jpg, args.reduce, args.quality, args.gamma, args.overwrite))

    t0 = time.time()
    completed = 0
    skipped = 0
    errors = 0

    with mp.Pool(processes=args.jobs) as pool:
        for ok, name, msg in pool.imap_unordered(process_slice_thumbnail, tasks):
            if ok:
                if "skipped" in msg:
                    skipped += 1
                else:
                    completed += 1
            else:
                errors += 1
                print(f"[ERROR] {name}: {msg}", file=sys.stderr)

            total_done = completed + skipped + errors
            if total_done % 10 == 0 or total_done == len(tasks):
                elapsed = time.time() - t0
                pct = (total_done / len(tasks)) * 100
                rate = total_done / elapsed if elapsed > 0 else 0
                print(f"[{total_done:>3}/{len(tasks)}] {pct:5.1f}% | generated={completed:<3} skipped={skipped:<3} err={errors:<2} | {rate:.1f} slices/sec")

    elapsed = time.time() - t0
    print("=" * 65)
    print(f"  DONE: {completed} generated, {skipped} skipped, {errors} errors in {elapsed:.1f}s ({len(tasks)/elapsed:.1f} slices/sec)")
    print(f"  Thumbnails saved to: {args.output_dir}")
    print("=" * 65)


if __name__ == "__main__":
    main()
