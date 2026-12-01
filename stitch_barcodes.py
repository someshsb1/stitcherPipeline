#!/usr/bin/env python3
"""
stitch_barcodes.py: Stitch per-position barcode spot detections into the same
mosaic coordinate frame as stitcher.py image mosaics.

Outputs:
1. Per-slice SWC files: {slice_prefix}_slice{z:04d}.swc
2. Per-slice Spatial Parquet files: {slice_prefix}_slice{z:04d}.parquet

Coordinate transformation matches stitcher.py:
  canvas_x = tx + lx - min_x
  canvas_y = ty + ly - min_y
where min_x, min_y are computed across all tiles with tile_crop applied.
For mouse_1k dataset with tile_crop=56,2720,0,2492:
  min_x = 0, min_y = 56
  canvas_x = tx + lx = seqb_global_x = x_um / 0.1102
  canvas_y = ty + ly - 56 = seqb_global_y - 56 = y_um / 0.1102 - 56
  slice = lz + 1 (1-based slice matching FP image slices)
"""

import argparse
import glob
import io
import math
import os
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fastparquet
import numpy as np
import pandas as pd
from bigstitcher_xml import load_bigstitcher_translations

try:
    import msgpack
except ImportError:
    msgpack = None

POS_RE = re.compile(r"Position(\d+)", re.IGNORECASE)


def parse_tile_id(path_str):
    """Extract integer position ID from filename or path (e.g. Position042 -> 42)."""
    name = Path(path_str).name
    m = POS_RE.search(name)
    if m:
        return int(m.group(1))
    return None


def read_minio_object(obj_path):
    """
    Read an object from filesystem or MinIO XL2 format without external S3 credentials.
    Supports inline data and part-based erasure/bitrot blocks.
    """
    if os.path.isfile(obj_path):
        with open(obj_path, "rb") as f:
            return f.read()

    xl_path = os.path.join(obj_path, "xl.meta")
    if not os.path.isfile(xl_path):
        raise FileNotFoundError("Neither file nor MinIO object found: {}".format(obj_path))

    with open(xl_path, "rb") as f:
        meta_bytes = f.read()

    idx = meta_bytes.find(b"\x83\xa4Type")
    if idx == -1:
        raise ValueError("Invalid MinIO xl.meta header in {}".format(xl_path))

    if msgpack is None:
        raise RuntimeError("msgpack package required to parse MinIO xl.meta")

    unpacker = msgpack.Unpacker(raw=False)
    unpacker.feed(meta_bytes[idx:])
    v2 = unpacker.unpack()["V2Obj"]

    if "x-minio-internal-inline-data" in v2.get("MetaSys", {}):
        size = v2["Size"]
        return meta_bytes[-size:]

    ddir_raw = v2["DDir"]
    if isinstance(ddir_raw, (bytes, bytearray)):
        ddir_str = str(uuid.UUID(bytes=bytes(ddir_raw)))
    else:
        ddir_str = ddir_raw
    data_dir = os.path.join(obj_path, ddir_str)

    bs = v2["EcBSize"]
    hs = 32
    part_sizes = v2["PartSizes"]
    chunks = []
    for part_idx, part_size in enumerate(part_sizes, 1):
        part_file = os.path.join(data_dir, "part.{}".format(part_idx))
        with open(part_file, "rb") as pf:
            part_raw = pf.read()
        n_blocks = math.ceil(part_size / bs)
        for b in range(n_blocks):
            start = b * (hs + bs) + hs
            end = min(start + bs, len(part_raw))
            chunks.append(part_raw[start:end])

    return b"".join(chunks)


def read_parquet_dataframe(path):
    """Read a parquet file from either a direct file path or a MinIO object directory."""
    raw = read_minio_object(path)
    pf = fastparquet.ParquetFile(io.BytesIO(raw))
    return pf.to_pandas()


def compute_mosaic_bounds(tile_translations, tile_crop=None):
    """Compute minimum canvas coordinates matching stitcher.py."""
    cx0 = tile_crop[2] if tile_crop else 0
    cy0 = tile_crop[0] if tile_crop else 0
    min_x = 10**18
    min_y = 10**18
    for tile_id, (tx, ty, tz) in tile_translations.items():
        min_x = min(min_x, int(math.floor(tx + cx0)))
        min_y = min(min_y, int(math.floor(ty + cy0)))
    return min_x, min_y


def process_tile_for_slices(
    path,
    tile_translations,
    position_base,
    min_x,
    min_y,
    tile_crop,
    z_start,
    z_end,
    filter_crop=True,
):
    """
    Read one tile parquet, filter for requested slice range (lz in [z_start-1, z_end-1]),
    compute canvas coordinates, and return per-slice records.
    """
    pos = parse_tile_id(path)
    if pos is None:
        return {}

    tile_idx = pos - position_base
    if tile_idx not in tile_translations:
        return {}

    tx, ty, tz = tile_translations[tile_idx]

    try:
        df = read_parquet_dataframe(path)
    except Exception as exc:
        print("WARN: failed to read {}: {}".format(path, exc), file=sys.stderr)
        return {}

    if len(df) == 0:
        return {}

    # Target lz indices: lz = slice_num - 1
    target_min_lz = z_start - 1
    target_max_lz = z_end - 1

    mask = (df["lz"] >= target_min_lz) & (df["lz"] <= target_max_lz)
    if filter_crop and tile_crop:
        cy0, cy1, cx0, cx1 = tile_crop
        mask &= (
            (df["lx"] >= cx0)
            & (df["lx"] < cx1)
            & (df["ly"] >= cy0)
            & (df["ly"] < cy1)
        )

    sub_df = df[mask].copy()
    if len(sub_df) == 0:
        return {}

    # Compute canvas coordinates
    sub_df["canvas_x"] = tx + sub_df["lx"] - min_x
    sub_df["canvas_y"] = ty + sub_df["ly"] - min_y
    sub_df["slice"] = (sub_df["lz"] + 1).astype(np.int32)

    # Group by slice
    slices_data = {}
    for s_val, group in sub_df.groupby("slice"):
        slices_data[int(s_val)] = group

    return slices_data


def write_slice_swc(out_path, df_slice, slice_num, prefix):
    """Write an SWC point cloud file for one slice with fast vectorized output."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    n = len(df_slice)
    node_ids = np.arange(1, n + 1)
    if "seg_label" in df_slice.columns:
        stypes = (df_slice["seg_label"].to_numpy() > 0).astype(np.int32)
    else:
        stypes = np.zeros(n, dtype=np.int32)

    cxs = df_slice["canvas_x"].to_numpy()
    cys = df_slice["canvas_y"].to_numpy()
    genes = df_slice["gene"].astype(str).to_numpy()
    if "pair_id" in df_slice.columns:
        pairs = df_slice["pair_id"].fillna("none").astype(str).to_numpy()
    else:
        pairs = np.full(n, "none", dtype=object)

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("# STITCHED BARCODE SPOTS SWC\n")
        f.write("# slice={}\n".format(slice_num))
        f.write("# nodes={}\n".format(n))
        f.write("# coordinate_frame=stitched_mosaic_canvas\n")
        f.write("# columns=id type x y z radius parent gene pair_id\n")
        for i in range(n):
            f.write(
                "{} {} {:.2f} {:.2f} {:.1f} 1.0 -1 {} {}\n".format(
                    node_ids[i], stypes[i], cxs[i], cys[i], float(slice_num), genes[i], pairs[i]
                )
            )


def write_slice_parquet(out_path, df_slice):
    """Write a spatial Parquet table for one slice."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Reset spot_id and organize columns
    cols_order = [
        "canvas_x",
        "canvas_y",
        "slice",
        "tile",
        "gene",
        "seg_label",
        "nuc_label",
        "pair_id",
        "seqb_cell_id",
        "lx",
        "ly",
        "lz",
        "x_um",
        "y_um",
        "z_um",
    ]
    present_cols = [c for c in cols_order if c in df_slice.columns]
    res_df = df_slice[present_cols].copy().reset_index(drop=True)
    res_df.insert(0, "spot_id", np.arange(1, len(res_df) + 1, dtype=np.int64))

    fastparquet.write(str(out_path), res_df, compression="SNAPPY")


def main():
    ap = argparse.ArgumentParser(
        description="Stitch per-position barcode spots into mosaic coordinates (SWC and Spatial Parquet)."
    )
    ap.add_argument(
        "--barcode_dir",
        required=True,
        help="Directory containing Position*.parquet files or MinIO folders",
    )
    ap.add_argument(
        "--xml",
        required=True,
        help="BigStitcher dataset XML defining tile translations",
    )
    ap.add_argument(
        "--xml_channel",
        type=int,
        default=0,
        help="XML channel index (default: 0)",
    )
    ap.add_argument(
        "--position_base",
        type=int,
        default=1,
        help="Tile offset: tile_index = position_id - position_base (default: 1)",
    )
    ap.add_argument(
        "--tile_crop",
        default="56,2720,0,2492",
        help="Bounding box crop y0,y1,x0,x1 (default: 56,2720,0,2492)",
    )
    ap.add_argument(
        "--z_start",
        type=int,
        default=1,
        help="First slice to process (1-based)",
    )
    ap.add_argument(
        "--z_end",
        type=int,
        default=201,
        help="Last slice to process (1-based)",
    )
    ap.add_argument(
        "--slice",
        type=int,
        default=None,
        help="Single slice shorthand (sets z_start and z_end to this value)",
    )
    ap.add_argument(
        "--out_swc_dir",
        default="",
        help="Output directory for per-slice SWC files",
    )
    ap.add_argument(
        "--out_parquet_dir",
        default="",
        help="Output directory for per-slice spatial parquet files",
    )
    ap.add_argument(
        "--slice_prefix",
        default="mouse_1k_FP",
        help="Prefix for generated output files (e.g. mouse_1k_FP)",
    )
    ap.add_argument(
        "--workers",
        type=int,
        default=16,
        help="Number of reader worker threads (default: 16)",
    )
    ap.add_argument(
        "--batch_slices",
        type=int,
        default=50,
        help="Number of slices to process per batch to conserve RAM (default: 50)",
    )
    ap.add_argument(
        "--skip_existing",
        action="store_true",
        help="Skip writing files for slices that already exist",
    )
    ap.add_argument(
        "--no_filter_crop",
        action="store_true",
        help="Do not filter spots falling in zero-padded tile crop areas",
    )

    args = ap.parse_args()

    if args.slice is not None:
        z_start = args.slice
        z_end = args.slice
    else:
        z_start = args.z_start
        z_end = args.z_end

    if not args.out_swc_dir and not args.out_parquet_dir:
        ap.error("Must specify at least one of --out_swc_dir or --out_parquet_dir")

    tile_crop = None
    if args.tile_crop:
        tile_crop = tuple(int(v.strip()) for v in args.tile_crop.split(","))

    print(
        "Loading tile translations from {} (channel {})...".format(
            args.xml, args.xml_channel
        )
    )
    tile_translations = load_bigstitcher_translations(args.xml, args.xml_channel)
    min_x, min_y = compute_mosaic_bounds(tile_translations, tile_crop)
    print(
        "Loaded {} tiles. Stitched canvas origin offset: min_x={}, min_y={}".format(
            len(tile_translations), min_x, min_y
        )
    )

    # Find tile parquet files
    parquet_entries = sorted(
        glob.glob(os.path.join(args.barcode_dir, "Position*.parquet"))
    )
    if not parquet_entries:
        parquet_entries = sorted(
            glob.glob(os.path.join(args.barcode_dir, "*", "Position*.parquet"))
        )
    if not parquet_entries:
        print(
            "ERROR: No Position*.parquet files found in {}".format(args.barcode_dir),
            file=sys.stderr,
        )
        return 1

    # Generate batch ranges
    batch_size = max(1, args.batch_slices)
    batches = []
    curr = z_start
    while curr <= z_end:
        b_end = min(curr + batch_size - 1, z_end)
        batches.append((curr, b_end))
        curr = b_end + 1

    print(
        "Scanning {} parquet tiles across {} batches (slices {}..{}, batch_size={}) with {} threads...".format(
            len(parquet_entries), len(batches), z_start, z_end, batch_size, args.workers
        )
    )
    t0 = time.time()
    filter_crop = not args.no_filter_crop

    swc_count = 0
    parquet_count = 0

    for b_idx, (b_start, b_end) in enumerate(batches, 1):
        # Check if all slices in batch already exist
        if args.skip_existing:
            all_exist = True
            for s_check in range(b_start, b_end + 1):
                tag = "slice{:04d}".format(s_check)
                swc_ok = not args.out_swc_dir or (Path(args.out_swc_dir) / "{}_{}.swc".format(args.slice_prefix, tag)).is_file()
                pq_ok = not args.out_parquet_dir or (Path(args.out_parquet_dir) / "{}_{}.parquet".format(args.slice_prefix, tag)).is_file()
                if not (swc_ok and pq_ok):
                    all_exist = False
                    break
            if all_exist:
                print("Batch {}/{} (slices {}..{}): all output files exist, skipping.".format(b_idx, len(batches), b_start, b_end))
                continue

        print("\n--- Batch {}/{} (slices {}..{}) ---".format(b_idx, len(batches), b_start, b_end))
        tb0 = time.time()

        def worker(path):
            return process_tile_for_slices(
                path,
                tile_translations,
                args.position_base,
                min_x,
                min_y,
                tile_crop,
                b_start,
                b_end,
                filter_crop=filter_crop,
            )

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            tile_results = list(pool.map(worker, parquet_entries))

        # Aggregate by slice for this batch
        slice_data_lists = {s: [] for s in range(b_start, b_end + 1)}
        for res in tile_results:
            for s_idx, df_sub in res.items():
                if s_idx in slice_data_lists:
                    slice_data_lists[s_idx].append(df_sub)

        tb_read = time.time() - tb0
        print("  Tile scan for batch {} complete in {:.2f}s".format(b_idx, tb_read))

        # Write output files for this batch
        for s_idx in range(b_start, b_end + 1):
            dfs = slice_data_lists[s_idx]
            if not dfs:
                continue

            tag = "slice{:04d}".format(s_idx)
            swc_path = Path(args.out_swc_dir) / "{}_{}.swc".format(args.slice_prefix, tag) if args.out_swc_dir else None
            pq_path = Path(args.out_parquet_dir) / "{}_{}.parquet".format(args.slice_prefix, tag) if args.out_parquet_dir else None

            if args.skip_existing:
                swc_exists = swc_path is None or swc_path.is_file()
                pq_exists = pq_path is None or pq_path.is_file()
                if swc_exists and pq_exists:
                    continue

            df_slice = pd.concat(dfs, ignore_index=True)
            print("  Slice {:04d}: {} spots".format(s_idx, len(df_slice)))

            if swc_path and not (args.skip_existing and swc_path.is_file()):
                write_slice_swc(swc_path, df_slice, s_idx, args.slice_prefix)
                swc_count += 1

            if pq_path and not (args.skip_existing and pq_path.is_file()):
                write_slice_parquet(pq_path, df_slice)
                parquet_count += 1

        del tile_results
        del slice_data_lists

    print(
        "DONE. Generated {} SWC files, {} Parquet files. Total time: {:.2f}s".format(
            swc_count, parquet_count, time.time() - t0
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
