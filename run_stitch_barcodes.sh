#!/usr/bin/env bash
set -euo pipefail
/home/someshbalani/miniforge3/bin/python3 /home/someshbalani/somesh/stitchingPipeline/stitch_barcodes.py \
  --barcode_dir /mnt/nfs/main/M38/main/minio/data/um1-data/202608-mouse-1k-barcode-1k-gene/barcode_spots \
  --xml /home/someshbalani/somesh/stitchingPipeline/202608-mouse-1k-barcode-1k-gene_FP.xml \
  --xml_channel 0 \
  --position_base 1 \
  --tile_crop 56,2720,0,2492 \
  --z_start 1 \
  --z_end 201 \
  --slice_prefix mouse_1k_FP \
  --out_swc_dir /mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/swc_stitched/slices \
  --out_parquet_dir /mnt/nfs/main/M38/main/stitched_outputs/mouse_1k/spatial_parquet/slices \
  --batch_slices 50 \
  --skip_existing \
  --workers 16
