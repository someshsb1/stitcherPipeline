#!/usr/bin/env python3
"""Stage single 2D slices from 3D Zarr stores into per-tile TIFFs for stitcher.py."""

from __future__ import print_function
import argparse
import glob
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

import numpy as np
import tifffile as tf

from zarr_reader import read_zarr_slice


def extract_one_tile(zarr_path, z_slice_1based, out_tile_path, array_name="image", overwrite=False):
    """Extract a 2D slice from one Zarr store and save as TIFF."""
    if os.path.exists(out_tile_path) and not overwrite:
        return "skip", out_tile_path, None

    z_0based = int(z_slice_1based) - 1
    try:
        img_2d = read_zarr_slice(zarr_path, z_0based, array_name=array_name)
        out_dir = os.path.dirname(out_tile_path)
        if not os.path.isdir(out_dir):
            os.makedirs(out_dir, exist_ok=True)
        tf.imwrite(out_tile_path, img_2d)
        return "ok", out_tile_path, None
    except Exception as exc:
        return "error", out_tile_path, str(exc)


def stage_slice_tiles(
    input_dir,
    z_slice,
    work_slice_dir,
    jobs=4,
    array_name="image",
    overwrite=False,
    logger=None,
):
    """
    Find all Position*.zarr under input_dir, extract slice z_slice, and write to work_slice_dir/PositionXXX/PositionXXX_sliceZZZZ.tif.
    """
    zarr_stores = sorted(glob.glob(os.path.join(input_dir, "Position*.zarr")))
    if not zarr_stores:
        # Check subdirectories
        zarr_stores = sorted(glob.glob(os.path.join(input_dir, "*", "Position*.zarr")))

    if not zarr_stores:
        raise RuntimeError("No Position*.zarr stores found under {}".format(input_dir))

    slice_tag = "slice{:04d}".format(int(z_slice))
    tasks = []
    for p in zarr_stores:
        base = os.path.basename(p)
        name = os.path.splitext(base)[0]  # Position001
        out_fov_dir = os.path.join(work_slice_dir, name)
        out_tif = os.path.join(out_fov_dir, "{}_{}.tif".format(name, slice_tag))
        tasks.append((p, int(z_slice), out_tif, array_name, overwrite))

    t0 = time.time()
    ok_count = 0
    skip_count = 0
    err_count = 0

    if jobs > 1:
        with ProcessPoolExecutor(max_workers=jobs) as executor:
            futures = [executor.submit(extract_one_tile, *t) for t in tasks]
            for fut in as_completed(futures):
                status, path, err = fut.result()
                if status == "ok":
                    ok_count += 1
                elif status == "skip":
                    skip_count += 1
                else:
                    err_count += 1
                    if logger:
                        logger("ERROR extracting {}: {}\n".format(path, err))
    else:
        for t in tasks:
            status, path, err = extract_one_tile(*t)
            if status == "ok":
                ok_count += 1
            elif status == "skip":
                skip_count += 1
            else:
                err_count += 1
                if logger:
                    logger("ERROR extracting {}: {}\n".format(path, err))

    dt = time.time() - t0
    msg = "EXTRACT_DONE slice={} ok={} skipped={} errors={} total={} elapsed={:.2f}s\n".format(
        z_slice, ok_count, skip_count, err_count, len(tasks), dt
    )
    if logger:
        logger(msg)
    else:
        sys.stdout.write(msg)

    return ok_count + skip_count, err_count


def main():
    ap = argparse.ArgumentParser(description="Extract 2D tile TIFFs from 3D Zarr stores for a given Z slice.")
    ap.add_argument("--input_dir", required=True, help="Directory containing Position*.zarr stores")
    ap.add_argument("--slice", type=int, required=True, help="1-based Z slice index")
    ap.add_argument("--work_dir", required=True, help="Output directory for staged TIFFs")
    ap.add_argument("--jobs", type=int, default=4, help="Parallel extract workers (default: 4)")
    ap.add_argument("--array", default="image", help="Array name inside Zarr (default: image)")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing tile TIFFs")
    args = ap.parse_args()

    ok, errs = stage_slice_tiles(
        input_dir=args.input_dir,
        z_slice=args.slice,
        work_slice_dir=args.work_dir,
        jobs=args.jobs,
        array_name=args.array,
        overwrite=args.overwrite,
    )
    sys.exit(0 if errs == 0 else 1)


if __name__ == "__main__":
    main()
