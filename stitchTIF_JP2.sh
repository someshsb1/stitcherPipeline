#!/usr/bin/env bash
set -euo pipefail

# -------------------------
# Usage
# -------------------------
if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <INPUT_TIF> <OUTPUT_JP2> [THREADS]"
  exit 1
fi

# -------------------------
# Args
# -------------------------
IN="$(realpath "$1")"
OUT_IN="$2"
THREADS="${3:-32}"

# Make OUT absolute safely (without requiring the file to exist)
OUT_DIR="$(dirname "$OUT_IN")"
OUT_BASE="$(basename "$OUT_IN")"
OUT_DIR_ABS="$(mkdir -p "$OUT_DIR" && cd "$OUT_DIR" && pwd)"
OUT="$OUT_DIR_ABS/$OUT_BASE"

# -------------------------
# Kakadu path (override via env if needed)
# -------------------------
KDU="${KDU:-/usr/local/bin/kdu_compress}"

# -------------------------
# Sanity checks
# -------------------------
[[ -f "$IN" ]] || { echo "ERROR: Input TIFF not found: $IN"; exit 1; }
command -v "$KDU" >/dev/null 2>&1 || {
  echo "ERROR: kdu_compress not found at: $KDU"
  exit 1
}

trap 'echo "ERROR: Kakadu failed (rc=$?) for IN=$IN OUT=$OUT" >&2' ERR

echo "Input   : $IN"
echo "Output  : $OUT"
echo "Threads : $THREADS"
echo

# -------------------------
# Run Kakadu (lossless reversible)
# -------------------------
"$KDU" \
  -i "$IN" \
  -o "$OUT" \
  Creversible=yes \
  Clevels=8 \
  Clayers=8 \
  Stiles="{512,512}" \
  Cblk="{32,32}" \
  Corder=RPCL \
  ORGgen_plt=yes \
  ORGtparts=R \
  Cuse_sop=yes \
  -num_threads "$THREADS"

echo "JP2 written: $OUT"

