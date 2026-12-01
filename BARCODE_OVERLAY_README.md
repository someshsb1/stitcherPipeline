# Barcode Data Stitching & Spatial Overlay Guide

This guide documents how the decoded barcode spot data from `s3://um1-data/202608-mouse-1k-barcode-1k-gene/` is transformed into the stitched image coordinate frame and exported as **per-slice SWC point clouds** and **spatial Parquet tables** that overlay directly onto the stitched BigTIFF and JPEG 2000 mosaics.

---

## 1. Dataset Architecture & Storage Layout

The dataset (`202608-mouse-1k-barcode-1k-gene`) combines 3D fluorescent protein (FP) tile stacks with 263+ million decoded barcode spots and 231,039 single-cell annotations:

```text
202608-mouse-1k-barcode-1k-gene/
├── fp_tiles/
│   ├── tile_manifest.csv                   # Per-tile spatial metadata and origins
│   └── Position001.zarr/ .. Position321.zarr/  # 3D FP voxel stacks (201 x 2720 x 2720)
├── barcode_spots/
│   ├── tile_config.csv                     # Tile stage offsets and normalized bounds
│   └── Position001.parquet .. Position321.parquet  # 263,139,301 decoded barcode spots
└── h5ad_and_cells/
    ├── unified_cell_lookup.parquet         # 231,039 annotated cells linked to tiles
    ├── master_cells.parquet                # Tabular metadata
    └── all_cells.h5ad                      # Master single-cell AnnData matrix
```

### Spot-Level Data (`barcode_spots/Position###.parquet`)
Each tile contains between 100,000 and 800,000 decoded barcode spots:
- `tile`: Integer tile ID (`1` .. `321`).
- `gene`: Barcode identifier (e.g. `bc50mer_10028`, `bc50mer_10095`).
- `lx, ly, lz`: 0-based pixel coordinates inside that tile's `2720 × 2720 × 201` voxel stack.
- `x_um, y_um, z_um`: Physical coordinates in micrometres ($0.1102\ \mu\text{m/px}$ in XY, $0.5\ \mu\text{m/slice}$ in Z).
- `seg_label`: Cell assignment territory ID (`0` = unassigned extracellular spot).
- `nuc_label`: Nuclear mask assignment ID (`0` = outside nucleus).
- `pair_id`: Foreign key joining to `all_cells.h5ad` / `master_cells.parquet`.
- `seqb_cell_id`: Unique nucleus segmentation identifier.

### MinIO Storage Format
Under `/mnt/nfs/main/M38/main/minio/data/um1-data/`, files are stored as MinIO XL2 directories containing `xl.meta` and data parts (`<UUID>/part.1`). The reader script (`stitch_barcodes.py`) natively parses this format without requiring external MinIO S3 credentials or downloading parts.

---

## 2. Spatial Coordinate Mathematics & Registration

### Canvas Geometry
When stitching the fluorescent protein tiles with active sensor bounding box cropping (`TILE_CROP=56,2720,0,2492`), the stitched output dimensions are:
- **Height ($H$)**: `51,611 px`
- **Width ($W$)**: `44,404 px`
- **Bounding Box Origin**:
  $$\text{min\_x} = 0 \text{ px}$$
  $$\text{min\_y} = 56 \text{ px (due to cropping rows 0..55 of zero-padding)}$$

### Mathematical Transformation
Every barcode spot in tile $k$ is registered to the stitched canvas via:

$$\begin{aligned}
\text{canvas\_x} &= t_x + l_x - \text{min\_x} = t_x + l_x = \text{seqb\_global\_x} = \frac{x_{\mu\text{m}}}{0.1102} \\
\text{canvas\_y} &= t_y + l_y - \text{min\_y} = t_y + l_y - 56 = \text{seqb\_global\_y} - 56 = \frac{y_{\mu\text{m}}}{0.1102} - 56 \\
\text{slice\_number} &= l_z + 1 \quad (\text{1-based; e.g. Slice 100 corresponds to } l_z = 99)
\end{aligned}$$

Where $(t_x, t_y)$ are the physical microscope stage translations defined in `202608-mouse-1k-barcode-1k-gene_FP.xml`.

> **Verification**: The discrepancy between physical micrometers ($\frac{x_{\mu\text{m}}}{0.1102}$) and stage coordinate placement ($t_x + l_x$) is **$0.0000\text{ px}$** across all tiles.

---

## 3. Generated Output Formats

### Format 1: Per-Slice SWC Point Clouds (`.swc`)
- **Location**: `${OUT_ROOT}/swc_stitched/slices/${GROUP}_${CH}_slice####.swc`
- **Specification**: Standard 7-column SWC format with extended metadata:
  ```text
  # STITCHED BARCODE SPOTS SWC
  # slice=100
  # nodes=1486286
  # coordinate_frame=stitched_mosaic_canvas
  # columns=id type x y z radius parent gene pair_id
  1 1 26421.21 2253.73 100.0 1.0 -1 bc50mer_10095 pair_000146
  2 1 26419.21 2258.73 100.0 1.0 -1 bc50mer_10095 pair_000146
  3 0 28012.21 2150.73 100.0 1.0 -1 bc50mer_10172 none
  ```
  - **`id`**: 1-based unique node index.
  - **`type`**: `1` (inside segmented cell territory, `seg_label > 0`) or `0` (unassigned).
  - **`x, y`**: Exact pixel coordinates on the stitched image canvas (`0..44404` and `0..51611`).
  - **`z`**: Slice number (`100.0`).
  - **`radius`**: `1.0` (standard spot point radius).
  - **`parent`**: `-1` (unconnected landmark point cloud).
  - **`gene`**: Decoded barcode identifier.
  - **`pair_id`**: Matched cell identifier (or `none`).
- **Compatibility**: Directly importable into **Neuroglancer**, **Vaa3D**, **Neurolucida**, **BigNeuron**, and validated by `check_pipeline_outputs.py --require_swc`.

### Format 2: Per-Slice Spatial Parquet Tables (`.parquet`)
- **Location**: `${OUT_ROOT}/spatial_parquet/slices/${GROUP}_${CH}_slice####.parquet`
- **Columns**:
  - `spot_id` (int64)
  - `canvas_x` (float64): Pixel X on stitched canvas
  - `canvas_y` (float64): Pixel Y on stitched canvas
  - `slice` (int32): 1-based slice index
  - `tile` (int16): Tile index (1..321)
  - `gene` (string): Decoded barcode gene name
  - `seg_label` (uint32): Segmented cell ID
  - `nuc_label` (uint32): Nuclear segment ID
  - `pair_id` (string): Cell ID in `all_cells.h5ad`
  - `seqb_cell_id` (string): Nucleus ID
  - `lx, ly, lz` (int16): Tile-local raw pixel coordinates
  - `x_um, y_um, z_um` (float64): Physical coordinates
- **Compatibility**: High-performance tabular storage (Snappy compressed, ~47 MB per slice) for **Scanpy**, **Squidpy**, **SpatialData**, **Seurat**, **Giotto**, and **Vitessce**.

---

## 4. How to Run

### Standalone Command (Single Slice or Range)

```bash
# Process Slice 100:
/home/someshbalani/miniforge3/bin/python3 stitch_barcodes.py \
  --barcode_dir /mnt/nfs/main/M38/main/minio/data/um1-data/202608-mouse-1k-barcode-1k-gene/barcode_spots \
  --xml 202608-mouse-1k-barcode-1k-gene_FP.xml \
  --tile_crop 56,2720,0,2492 \
  --slice 100 \
  --slice_prefix mouse_1k_FP \
  --out_swc_dir /mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/swc_stitched/slices \
  --out_parquet_dir /mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/spatial_parquet/slices \
  --workers 16

# Process All 201 Slices:
/home/someshbalani/miniforge3/bin/python3 stitch_barcodes.py \
  --barcode_dir /mnt/nfs/main/M38/main/minio/data/um1-data/202608-mouse-1k-barcode-1k-gene/barcode_spots \
  --xml 202608-mouse-1k-barcode-1k-gene_FP.xml \
  --tile_crop 56,2720,0,2492 \
  --z_start 1 \
  --z_end 201 \
  --slice_prefix mouse_1k_FP \
  --out_swc_dir /mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/swc_stitched/slices \
  --out_parquet_dir /mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/spatial_parquet/slices \
  --workers 16
```

### Integrated Pipeline Execution

`stitch_barcodes.py` is fully wired into `run_pipeline.sh`. When `ENABLE_SWC_STITCH=1` is set in your configuration environment file:

```bash
# Run pipeline with image stitching, mosaic correction, and barcode overlay:
./run_pipeline.sh configs/mouse_1k_barcode_fp.env
```

The pipeline automatically detects Parquet barcode tiles under `SWC_INPUT_DIR` or `BARCODE_INPUT_DIR`, generates both the SWC and Spatial Parquet slice files, and validates them against the expected slice list via `check_pipeline_outputs.py`.

---

## 5. Verified Slice 100 Output Files

- **SWC Point Cloud (87 MiB, 1,486,286 spots)**:
  `/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/swc_stitched/slices/mouse_1k_FP_slice0100.swc`
- **Spatial Parquet Table (47 MiB, 1,486,286 spots)**:
  `/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/spatial_parquet/slices/mouse_1k_FP_slice0100.parquet`
- **Mosaic Corrected Stitched JP2 (945 MiB)**:
  `/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/mosaic_corrected/mouse_1k/JP2/mouse_1k_FP_slice0100_stitched_mosaic_corrected.jp2`
- **Mosaic Corrected Stitched BigTIFF (4.3 GiB)**:
  `/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/mosaic_corrected/mouse_1k/TIFF/mouse_1k_FP_slice0100_stitched_mosaic_corrected.tif`
