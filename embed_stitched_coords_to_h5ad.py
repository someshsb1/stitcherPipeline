#!/usr/bin/env python3
"""
embed_stitched_coords_to_h5ad.py: Inject stitched canvas coordinates into
cell-level datasets and export per-slice cell centroid overlays (SWC & Parquet).

Coordinate transformation matches stitcher.py and stitch_barcodes.py:
  canvas_x = seqb_global_x - crop_x0
  canvas_y = seqb_global_y - crop_y0
  canvas_slice = seqb_fov_z + 1 (1-based slice index matching FP image slices)

For mouse_1k dataset with tile_crop=56,2720,0,2492:
  crop_x0 = 0
  crop_y0 = 56
"""

import argparse
import io
import math
import os
import sys
import time
from pathlib import Path

import anndata as ad
import fastparquet
import numpy as np
import pandas as pd

# Reuse MinIO object reader from stitch_barcodes
from stitch_barcodes import read_minio_object

# Standard rank4 cell types mapped to integer categories for SWC visualization
RANK4_ORDER = [
    "Telencephalon projecting excitatory neurons",
    "Astrocytes",
    "Di- and mesencephalon excitatory neurons",
    "Oligodendrocytes",
    "Di- and mesencephalon inhibitory neurons",
    "Vascular and leptomeningeal cells",
    "Unclassified",
    "Dentate gyrus granule neurons",
    "Telencephalon inhibitory interneurons",
    "Vascular endothelial cells",
    "Microglia",
    "Oligodendrocyte precursor cells",
    "Cholinergic and monoaminergic neurons",
    "Vascular smooth muscle cells",
    "Perivascular macrophages",
    "Ependymal cells",
    "Pericytes",
    "Peptidergic neurons",
]
RANK4_TO_INT = {name: i + 1 for i, name in enumerate(RANK4_ORDER)}


def write_cell_swc(out_path, df_slice, slice_num, prefix):
    """Write an SWC point cloud for cell centroids in a single slice."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    n = len(df_slice)
    node_ids = np.arange(1, n + 1)
    cxs = df_slice["canvas_x"].to_numpy()
    cys = df_slice["canvas_y"].to_numpy()
    types = [RANK4_TO_INT.get(str(t), 0) for t in df_slice["rank4"]]
    cell_types = df_slice["rank4"].astype(str).replace("nan", "Unknown").to_numpy()
    pairs = df_slice["pair_id"].astype(str).to_numpy()
    ccf = (
        df_slice["ccf_region_acronym"]
        .astype(str)
        .replace("nan", "none")
        .replace("<NA>", "none")
        .to_numpy()
    )

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("# STITCHED CELL CENTROIDS SWC\n")
        f.write("# slice={}\n".format(slice_num))
        f.write("# cells={}\n".format(n))
        f.write("# coordinate_frame=stitched_mosaic_canvas\n")
        f.write("# columns=id type x y z radius parent cell_type ccf pair_id\n")
        f.write("# type_mapping:\n")
        for k, v in RANK4_TO_INT.items():
            f.write("#   {} = {}\n".format(v, k))
        for i in range(n):
            ct_clean = cell_types[i].replace(" ", "_")
            f.write(
                "{} {} {:.2f} {:.2f} {:.1f} 15.0 -1 {} {} {}\n".format(
                    node_ids[i],
                    types[i],
                    cxs[i],
                    cys[i],
                    float(slice_num),
                    ct_clean,
                    ccf[i],
                    pairs[i],
                )
            )


def write_cell_parquet(out_path, df_slice):
    """Write a rich spatial Parquet table for cell centroids in a single slice."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    cols = [
        "pair_id",
        "canvas_x",
        "canvas_y",
        "canvas_slice",
        "rank4",
        "rank3",
        "rank5",
        "ccf_region_acronym",
        "ccf_region_name",
        "fp_positive",
        "seqb_fov_id",
        "seqb_seg_label",
        "total_counts_seqb",
        "total_counts_seqa",
        "barcode_dominant_barcode",
        "seqb_global_x",
        "seqb_global_y",
        "seqb_global_z",
    ]
    present_cols = [c for c in cols if c in df_slice.columns]
    res_df = df_slice[present_cols].copy().reset_index(drop=True)
    res_df.insert(0, "cell_idx", np.arange(1, len(res_df) + 1, dtype=np.int32))

    fastparquet.write(str(out_path), res_df, compression="SNAPPY")


def main():
    ap = argparse.ArgumentParser(
        description="Inject stitched canvas coordinates into cell metadata and export per-slice overlays."
    )
    ap.add_argument(
        "--input_dir",
        default="/mnt/nfs/main/M38/main/minio/data/um1-data/202608-mouse-1k-barcode-1k-gene/h5ad_and_cells",
        help="Path to directory containing h5ad_and_cells release files",
    )
    ap.add_argument(
        "--out_dir",
        default="/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/h5ad_and_cells_stitched",
        help="Path to output directory for stitched cell tables and h5ad",
    )
    ap.add_argument(
        "--cell_swc_dir",
        default="/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/cell_centroids/swc",
        help="Path to output directory for per-slice cell centroid SWC files",
    )
    ap.add_argument(
        "--cell_parquet_dir",
        default="/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/cell_centroids/parquet",
        help="Path to output directory for per-slice cell centroid Parquet files",
    )
    ap.add_argument(
        "--crop_y0",
        type=float,
        default=56.0,
        help="Top sensor crop offset in pixels (default: 56.0)",
    )
    ap.add_argument(
        "--crop_x0",
        type=float,
        default=0.0,
        help="Left sensor crop offset in pixels (default: 0.0)",
    )
    ap.add_argument(
        "--z_start",
        type=int,
        default=1,
        help="Start slice index (default: 1)",
    )
    ap.add_argument(
        "--z_end",
        type=int,
        default=201,
        help="End slice index (default: 201)",
    )
    ap.add_argument(
        "--slice_prefix",
        default="mouse_1k_cells",
        help="Prefix for generated per-slice files",
    )
    ap.add_argument(
        "--skip_h5ad",
        action="store_true",
        help="Skip writing all_cells_stitched.h5ad (only update parquets and per-slice overlays)",
    )

    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    swc_dir = Path(args.cell_swc_dir)
    swc_dir.mkdir(parents=True, exist_ok=True)
    parquet_dir = Path(args.cell_parquet_dir)
    parquet_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    print("================================================================================")
    print("Injecting Stitched Coordinates into Cell-Level Metadata")
    print("Input Directory    : {}".format(args.input_dir))
    print("Output Directory   : {}".format(args.out_dir))
    print("SWC Directory      : {}".format(args.cell_swc_dir))
    print("Parquet Directory  : {}".format(args.cell_parquet_dir))
    print("Crop Offsets       : crop_x0={}, crop_y0={}".format(args.crop_x0, args.crop_y0))
    print("================================================================================")

    # 1. Process master_cells.parquet
    master_path = os.path.join(args.input_dir, "master_cells.parquet")
    print("\n[1/4] Reading {}...".format(master_path))
    raw_master = read_minio_object(master_path)
    df_master = fastparquet.ParquetFile(io.BytesIO(raw_master)).to_pandas()
    print("  Loaded {} cells with {} columns".format(len(df_master), len(df_master.columns)))

    df_master["canvas_x"] = df_master["seqb_global_x"] - args.crop_x0
    df_master["canvas_y"] = df_master["seqb_global_y"] - args.crop_y0
    df_master["canvas_slice"] = (df_master["seqb_fov_z"] + 1).astype(np.int32)

    out_master_path = out_dir / "master_cells_stitched.parquet"
    print("  Writing stitched master_cells to {}...".format(out_master_path))
    fastparquet.write(str(out_master_path), df_master, compression="SNAPPY")
    print("  Done (size: {:.2f} MiB)".format(out_master_path.stat().st_size / (1024 * 1024)))

    # 2. Process unified_cell_lookup.parquet
    lookup_path = os.path.join(args.input_dir, "unified_cell_lookup.parquet")
    print("\n[2/4] Reading {}...".format(lookup_path))
    raw_lookup = read_minio_object(lookup_path)
    df_lookup = fastparquet.ParquetFile(io.BytesIO(raw_lookup)).to_pandas()
    print("  Loaded {} lookup rows".format(len(df_lookup)))

    df_lookup["canvas_x"] = df_lookup["seqb_global_x"] - args.crop_x0
    df_lookup["canvas_y"] = df_lookup["seqb_global_y"] - args.crop_y0
    df_lookup["canvas_slice"] = (df_lookup["tile_z_px"] + 1).astype(np.int32)

    out_lookup_path = out_dir / "unified_cell_lookup_stitched.parquet"
    print("  Writing stitched unified_cell_lookup to {}...".format(out_lookup_path))
    fastparquet.write(str(out_lookup_path), df_lookup, compression="SNAPPY")
    print("  Done (size: {:.2f} MiB)".format(out_lookup_path.stat().st_size / (1024 * 1024)))

    # 3. Process all_seqb_nuclei_287272.parquet
    nuclei_path = os.path.join(args.input_dir, "all_seqb_nuclei_287272.parquet")
    print("\n[3/4] Reading {}...".format(nuclei_path))
    raw_nuclei = read_minio_object(nuclei_path)
    df_nuclei = fastparquet.ParquetFile(io.BytesIO(raw_nuclei)).to_pandas()
    print("  Loaded {} segmented nuclei".format(len(df_nuclei)))

    # Convert physical micrometers to canvas pixels
    df_nuclei["canvas_x"] = df_nuclei["x_um"] / 0.1102 - args.crop_x0
    df_nuclei["canvas_y"] = df_nuclei["y_um"] / 0.1102 - args.crop_y0
    df_nuclei["canvas_slice"] = (df_nuclei["tile_z_px"] + 1).astype(np.int32)

    out_nuclei_path = out_dir / "all_seqb_nuclei_stitched.parquet"
    print("  Writing stitched all_seqb_nuclei to {}...".format(out_nuclei_path))
    fastparquet.write(str(out_nuclei_path), df_nuclei, compression="SNAPPY")
    print("  Done (size: {:.2f} MiB)".format(out_nuclei_path.stat().st_size / (1024 * 1024)))

    # 4. Generate Per-Slice Cell Centroid SWC & Parquet Overlays
    print("\nGenerating per-slice cell centroid SWC and Spatial Parquet overlays...")
    swc_count = 0
    parquet_count = 0
    grouped_cells = dict(tuple(df_master.groupby("canvas_slice")))

    for s_idx in range(args.z_start, args.z_end + 1):
        if s_idx not in grouped_cells:
            continue
        sub_df = grouped_cells[s_idx]
        tag = "slice{:04d}".format(s_idx)

        # Write SWC
        swc_file = swc_dir / "{}_{}.swc".format(args.slice_prefix, tag)
        write_cell_swc(swc_file, sub_df, s_idx, args.slice_prefix)
        swc_count += 1

        # Write Parquet
        parquet_file = parquet_dir / "{}_{}.parquet".format(args.slice_prefix, tag)
        write_cell_parquet(parquet_file, sub_df)
        parquet_count += 1

    print("  Generated {} cell SWC files and {} cell Parquet files".format(swc_count, parquet_count))

    # 5. Process all_cells.h5ad
    if not args.skip_h5ad:
        h5ad_path = os.path.join(args.input_dir, "all_cells.h5ad")
        print("\n[4/4] Reading and updating {}...".format(h5ad_path))
        raw_h5ad = read_minio_object(h5ad_path)
        adata = ad.read_h5ad(io.BytesIO(raw_h5ad))
        print("  Loaded AnnData: {}".format(adata))

        # Inject into obs
        adata.obs["canvas_x"] = adata.obs["seqb_global_x"] - args.crop_x0
        adata.obs["canvas_y"] = adata.obs["seqb_global_y"] - args.crop_y0
        adata.obs["canvas_slice"] = (adata.obs["seqb_fov_z"] + 1).astype(np.int32)

        # Inject into obsm
        adata.obsm["spatial_stitched_px"] = np.column_stack(
            [adata.obs["canvas_x"].to_numpy(), adata.obs["canvas_y"].to_numpy()]
        )
        adata.obsm["spatial_stitched_slice"] = adata.obs["canvas_slice"].to_numpy()

        out_h5ad_path = out_dir / "all_cells_stitched.h5ad"
        print("  Writing updated AnnData to {}...".format(out_h5ad_path))
        adata.write_h5ad(out_h5ad_path, compression="gzip")
        print("  Done (size: {:.2f} MiB)".format(out_h5ad_path.stat().st_size / (1024 * 1024)))

    t_total = time.time() - t0
    print("\n================================================================================")
    print("SUCCESS: All cell metadata and centroid overlays generated in {:.2f}s".format(t_total))
    print("================================================================================")
    return 0


if __name__ == "__main__":
    sys.exit(main())
