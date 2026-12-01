#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <INPUT_TIF> <OUTPUT_JP2> [THREADS]"
  echo
  echo "Optional env:"
  echo "  CORRECTED_TIF=/path/corrected.tif"
  echo "  KEEP_CORRECTED_TIF=1"
  echo "  MOSAIC_SIGMA_X=1024 MOSAIC_SIGMA_Y=1024"
  echo "  MOSAIC_INCLUDE_ZERO=1"
  exit 1
fi

IN="$(realpath "$1")"
OUT_JP2="$2"
THREADS="${3:-32}"

[[ -f "$IN" ]] || { echo "ERROR: Input TIFF not found: $IN"; exit 1; }

OUT_DIR="$(dirname "$OUT_JP2")"
OUT_BASE="$(basename "$OUT_JP2")"
OUT_DIR_ABS="$(mkdir -p "$OUT_DIR" && cd "$OUT_DIR" && pwd)"
OUT_JP2_ABS="$OUT_DIR_ABS/$OUT_BASE"

TMP_ROOT="${TMP_ROOT:-/tmp/_mosaic_correct}"
mkdir -p "$TMP_ROOT"

if [[ -n "${CORRECTED_TIF:-}" ]]; then
  CORR_TIF="$CORRECTED_TIF"
else
  stem="$(basename "$IN")"
  stem="${stem%.*}"
  CORR_TIF="$TMP_ROOT/${stem}_mosaic_corrected.tif"
fi

PROFILE_NPZ="${PROFILE_NPZ:-${CORR_TIF%.tif}_profiles.npz}"

correct_cmd=(
  python3 "$(dirname "$0")/correct_mosaic_tif.py"
  "$IN"
  "$CORR_TIF"
  --sigma_x "${MOSAIC_SIGMA_X:-1024}"
  --sigma_y "${MOSAIC_SIGMA_Y:-1024}"
  --chunk_rows "${MOSAIC_CHUNK_ROWS:-256}"
  --min_factor "${MOSAIC_MIN_FACTOR:-0.25}"
  --max_factor "${MOSAIC_MAX_FACTOR:-4.0}"
  --profiles_out "$PROFILE_NPZ"
)

if [[ "${MOSAIC_INCLUDE_ZERO:-0}" == "1" ]]; then
  correct_cmd+=(--include_zero)
fi

echo "Correcting mosaic TIFF..."
"${correct_cmd[@]}"
echo

echo "Compressing corrected TIFF to JP2..."
"$(dirname "$0")/stitchTIF_JP2.sh" "$CORR_TIF" "$OUT_JP2_ABS" "$THREADS"

if [[ "${KEEP_CORRECTED_TIF:-0}" != "1" && -z "${CORRECTED_TIF:-}" ]]; then
  rm -f "$CORR_TIF"
  echo "Removed temporary corrected TIFF: $CORR_TIF"
else
  echo "Corrected TIFF kept: $CORR_TIF"
fi

echo "Profiles saved: $PROFILE_NPZ"
