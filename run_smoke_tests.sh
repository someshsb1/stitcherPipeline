#!/usr/bin/env bash
set -euo pipefail

TMP_ROOT="${TMPDIR:-/tmp}/stitch_pipeline_smoke.$$"
mkdir -p "$TMP_ROOT"
trap 'rm -rf "$TMP_ROOT"' EXIT

echo "Smoke test workspace: $TMP_ROOT"

# Ensure a modern python environment with tifffile / zarr is used if available
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c "import tifffile" >/dev/null 2>&1; then
  if [[ -x "/home/someshbalani/miniforge3/bin/python3" ]]; then
    export PATH="/home/someshbalani/miniforge3/bin:$PATH"
  fi
fi

if ! python3 -c "import numpy, tifffile" >/dev/null 2>&1; then
  echo "SKIP: smoke tests require numpy and tifffile. Install with: pip install -r requirements.txt"
  exit 0
fi

python3 - <<'PY' "$TMP_ROOT"
import sys
from pathlib import Path
import numpy as np
import tifffile as tiff

root = Path(sys.argv[1])
img = (np.arange(64 * 64, dtype=np.uint16).reshape(64, 64) % 1024)
tiff.imwrite(root / "input.tif", img)
PY

python3 ./correct_mosaic_tif.py \
  "$TMP_ROOT/input.tif" \
  "$TMP_ROOT/corrected.tif" \
  --sigma_x 4 \
  --sigma_y 4 \
  --min_factor 0.5 \
  --max_factor 2.0

test -f "$TMP_ROOT/corrected.tif"
test ! -f "$TMP_ROOT/corrected.tif.tmp"

mkdir -p "$TMP_ROOT/out/A1/TIFF" "$TMP_ROOT/out/A1/JP2"
touch "$TMP_ROOT/out/A1/TIFF/A1_ch01_slice0001_stitched.tif"
touch "$TMP_ROOT/out/A1/JP2/A1_ch01_slice0001_stitched.jp2"

python3 ./check_pipeline_outputs.py \
  --out_root "$TMP_ROOT/out" \
  --group A1 \
  --ch ch01 \
  --expected_slices 1 \
  --require_tiff \
  --require_jp2

echo "SMOKE TESTS OK"
