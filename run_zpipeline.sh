#!/usr/bin/env bash
set -euo pipefail

# -------------------------
# Required args
# -------------------------
if [[ $# -lt 5 ]]; then
  echo "Usage: $0 <INPUT_ROOT> <OUT_ROOT> <GROUP> <WL> <DATASET_XML>"
  echo "Example: $0 /mnt/nfs/.../20260315-1k-1733gene /mnt/nfs/.../stitched_outputs A2 ch03 ./20260315-1k-1733gene_A2_round1_ch03_ch04.xml"
  exit 1
fi

canon_path() {
  local p="$1"
  if [[ "$p" == s3://* ]]; then
    echo "$p"
  else
    realpath "$p"
  fi
}

# Ensure a modern python environment with tifffile / zarr is used if available
if [[ -x "/home/someshbalani/miniforge3/bin/python3" ]]; then
  export PATH="/home/someshbalani/miniforge3/bin:$PATH"
fi

INPUT_ROOT="$(canon_path "$1")"
OUT_ROOT="$(realpath "$2")"
GROUP="$3"
WL="$4"
DATASET_XML="$(realpath "$5")"

# -------------------------
# Optional env file loading
# -------------------------
# This is mainly for MinIO credentials (MINIO_*), but can include any env overrides.
# - If `MINIO_ENV_FILE` is set, source it.
# - Else, if a `.env` exists in the current working directory, source it.
# The file should contain plain `export KEY=value` lines.
if [[ -n "${MINIO_ENV_FILE:-}" ]]; then
  # shellcheck disable=SC1090
  source "$MINIO_ENV_FILE"
elif [[ -f ".env" ]]; then
  # shellcheck disable=SC1091
  source ".env"
fi

# -------------------------
# Tunables (env overrides)
# -------------------------
JOBS="${JOBS:-2}"                 # parallel slices
KDU_THREADS="${KDU_THREADS:-16}"  # per-slice kdu threads

# page-read robustness (s3fs/fuse)
RETRIES="${RETRIES:-5}"           # retries per stack read
BACKOFF="${BACKOFF:-0.2}"         # base sleep seconds between retries
PAGE_TIMEOUT="${PAGE_TIMEOUT:-25}" #seconds timeout per attempt (open+seek+decode)

WORK_ROOT="${WORK_ROOT:-$OUT_ROOT/_zslice_work}"
TMP_ROOT="${TMP_ROOT:-$OUT_ROOT/_zslice_tmp}"

# slice range
Z_START="${Z_START:-1}"
Z_END="${Z_END:-201}"

# stitch behavior
OVERWRITE="${OVERWRITE:-0}"       # 1 to overwrite outputs
DRY_RUN="${DRY_RUN:-0}"           # 1 = stitcher dry-run only
OVERLAP="${OVERLAP:-max}"         # max is usually what you want for fluoro, blend for feathering
FEATHER_PX="${FEATHER_PX:-200}"   # feather width for blend overlap in pixels
FLATFIELD_PROFILE="${FLATFIELD_PROFILE:-}" # optional 2D flat-field profile (.npy)
TILE_CROP="${TILE_CROP:-}"         # optional tile crop y0,y1,x0,x1 (e.g. 56,2720,0,2492)
XML_CHANNEL="${XML_CHANNEL:-0}"   # for THIS dataset it doesn't matter (channels identical)
FORCE_OFFSET="${FORCE_OFFSET:-0}" # deterministic; for your extracted F#### folders this is right
DIRECT_FROM_STACKS="${DIRECT_FROM_STACKS:-1}" # 1 = stitch directly from stacks (no tile TIFFs)
SKIP_EXISTING_TILES="${SKIP_EXISTING_TILES:-0}" # 1 = skip already-extracted per-tile TIFFs
INPUT_SUBDIR="${INPUT_SUBDIR:-}"              # optional subdir under group (e.g. round1)

# Optional rsync after all slices finish
RSYNC_DEST="${RSYNC_DEST:-}"           # e.g. ubuntu@brainviewer.org
RSYNC_DEST_DIR="${RSYNC_DEST_DIR:-}"   # e.g. /brainimg6/w1s2L_stitched_out
RSYNC_SSH_KEY="${RSYNC_SSH_KEY:-}"     # optional pem path
RSYNC_OPTS="${RSYNC_OPTS:--avh --progress}"
RSYNC_EACH="${RSYNC_EACH:-0}"          # 1 = rsync each slice as it finishes
LOG_ROOT="${LOG_ROOT:-}"               # optional override for logs root
OUTPUT_LAYOUT="${OUTPUT_LAYOUT:-legacy}" # legacy or stitched_outputs
KEEP_TIFF="${KEEP_TIFF:-0}"            # 1 to keep stitched TIFF

mkdir -p "$OUT_ROOT" "$WORK_ROOT" "$TMP_ROOT"

# sanity: ensure work/tmp are writable
df -h "$WORK_ROOT" "$TMP_ROOT" | sed -n '1,2p'
test -w "$WORK_ROOT" && test -w "$TMP_ROOT"

echo "INPUT_ROOT   : $INPUT_ROOT"
echo "OUT_ROOT     : $OUT_ROOT"
echo "GROUP        : $GROUP"
echo "WL           : $WL"
echo "XML          : $DATASET_XML"
echo "JOBS         : $JOBS"
echo "KDU_THREADS  : $KDU_THREADS"
echo "Z_RANGE      : $Z_START..$Z_END"
echo "WORK_ROOT    : $WORK_ROOT"
echo "TMP_ROOT     : $TMP_ROOT"
echo "DRY_RUN      : $DRY_RUN"
echo "OVERLAP      : $OVERLAP"
echo "FEATHER_PX   : $FEATHER_PX"
echo "XML_CHANNEL  : $XML_CHANNEL"
echo "FORCE_OFFSET : $FORCE_OFFSET"
echo "RETRIES      : $RETRIES"
echo "BACKOFF      : $BACKOFF"
echo "PAGE_TIMEOUT : $PAGE_TIMEOUT"
echo "SKIP_EXISTING_TILES : $SKIP_EXISTING_TILES"
echo "INPUT_SUBDIR : ${INPUT_SUBDIR:-<none>}"
echo "LOG_ROOT    : ${LOG_ROOT:-<out_root>}"
echo "OUTPUT_LAYOUT : $OUTPUT_LAYOUT"
echo "KEEP_TIFF   : $KEEP_TIFF"
echo "RSYNC_EACH   : $RSYNC_EACH"
echo

# Build slice list
# Use local temp by default to avoid permission issues on shared mounts.
TMPDIR="${TMPDIR:-/tmp/_zslice_tmpdir}"
mkdir -p "$TMPDIR"

SLICE_LIST="$(mktemp -p "$TMPDIR" zslice_list.XXXXXX)"
trap 'rm -f "$SLICE_LIST"' EXIT

if [[ -n "${SLICES:-}" ]]; then
  for z in $SLICES; do
    echo "$z" >> "$SLICE_LIST"
  done
else
  for z in $(seq "$Z_START" "$Z_END"); do
    echo "$z" >> "$SLICE_LIST"
  done
fi

run_one() {
  local z="$1"

  local cmd=(python3 "$(realpath ./zslice_worker.py)" "$INPUT_ROOT" "$OUT_ROOT"
    --group "$GROUP"
    --wl "$WL"
    --slice "$z"
    --dataset_xml "$(realpath "$DATASET_XML")"
    --work_root "$WORK_ROOT"
    --tmp_root "$TMP_ROOT"
    --retries "$RETRIES"
    --backoff "$BACKOFF"
    --page_timeout "$PAGE_TIMEOUT"
    --kdu_threads "$KDU_THREADS"
    --stitcher_py "$(realpath ./stitcher.py)"
    --kdu_script "$(realpath ./stitchTIF_JP2.sh)"
    --overlap "$OVERLAP"
    --feather_px "$FEATHER_PX"
    --xml_channel "$XML_CHANNEL"
    --force_offset "$FORCE_OFFSET"
  )
  if [[ -n "$TILE_CROP" ]]; then
    cmd+=(--tile_crop "$TILE_CROP")
  fi
  if [[ -n "$FLATFIELD_PROFILE" ]]; then
    cmd+=(--flatfield_profile "$FLATFIELD_PROFILE")
  fi
  cmd+=(--output_layout "$OUTPUT_LAYOUT" --keep_tiff "$KEEP_TIFF")
  if [[ -n "$INPUT_SUBDIR" ]]; then
    cmd+=(--input_subdir "$INPUT_SUBDIR")
  fi
  if [[ -n "$LOG_ROOT" ]]; then
    cmd+=(--log_root "$LOG_ROOT")
  fi

  if [[ "$OVERWRITE" == "1" ]]; then
    cmd+=(--overwrite)
  fi
  if [[ "$DRY_RUN" == "1" ]]; then
    cmd+=(--dry_run)
  fi
  if [[ "$DIRECT_FROM_STACKS" == "1" ]]; then
    cmd+=(--direct_from_stacks)
  fi
  if [[ "$SKIP_EXISTING_TILES" == "1" ]]; then
    cmd+=(--skip_existing_tiles)
  fi

  "${cmd[@]}"

  if [[ "$RSYNC_EACH" == "1" && -n "$RSYNC_DEST" && -n "$RSYNC_DEST_DIR" && "$DRY_RUN" != "1" ]]; then
    local slice_tag
    slice_tag="$(printf "slice%04d" "$z")"
    local src="$OUT_ROOT/$GROUP/$WL/${GROUP}_${WL}_${slice_tag}_stitched.jp2"
    if [[ -f "$src" ]]; then
      local rsync_log_dir="$OUT_ROOT/_logs/_rsync"
      mkdir -p "$rsync_log_dir"
      local rsync_ts
      rsync_ts="$(date +%Y%m%d_%H%M%S)"
      local rsync_log="$rsync_log_dir/rsync_${GROUP}__${WL}__${slice_tag}__${rsync_ts}.log"
      {
        echo "RSYNC_START $(date -Is) dest=${RSYNC_DEST}:${RSYNC_DEST_DIR} slice=${slice_tag}"
        echo "RSYNC_OPTS ${RSYNC_OPTS}"
      } >> "$rsync_log"
      local ssh_part=()
      if [[ -n "$RSYNC_SSH_KEY" ]]; then
        ssh_part=(-e "ssh -i $RSYNC_SSH_KEY -o StrictHostKeyChecking=no")
      fi
      if command -v flock >/dev/null 2>&1; then
        flock "$rsync_log_dir/rsync.lock" rsync $RSYNC_OPTS "${ssh_part[@]}" \
          "$src" \
          "$RSYNC_DEST:$RSYNC_DEST_DIR/$GROUP/$WL/" \
          >> "$rsync_log" 2>&1
      else
        rsync $RSYNC_OPTS "${ssh_part[@]}" \
          "$src" \
          "$RSYNC_DEST:$RSYNC_DEST_DIR/$GROUP/$WL/" \
          >> "$rsync_log" 2>&1
      fi
      local rc=$?
      echo "RSYNC_DONE $(date -Is) rc=$rc" >> "$rsync_log"
    fi
  fi
}

export -f run_one
export INPUT_ROOT OUT_ROOT GROUP WL DATASET_XML WORK_ROOT TMP_ROOT
export RETRIES BACKOFF PAGE_TIMEOUT KDU_THREADS OVERWRITE DRY_RUN OVERLAP FEATHER_PX FLATFIELD_PROFILE TILE_CROP XML_CHANNEL FORCE_OFFSET DIRECT_FROM_STACKS SKIP_EXISTING_TILES RSYNC_EACH RSYNC_DEST RSYNC_DEST_DIR RSYNC_SSH_KEY RSYNC_OPTS OUTPUT_LAYOUT KEEP_TIFF INPUT_SUBDIR LOG_ROOT

# IMPORTANT: pass the slice as $1 inside bash -c
# (this avoids the common "$@" confusion)
cat "$SLICE_LIST" | xargs -n 1 -P "$JOBS" bash -c 'run_one "$1"' _

echo
echo "DONE. Outputs under: $OUT_ROOT/$GROUP/$WL"
echo "Logs under          : $OUT_ROOT/_logs/$GROUP/$WL"

if [[ -n "$RSYNC_DEST" && -n "$RSYNC_DEST_DIR" && "$DRY_RUN" != "1" && "$RSYNC_EACH" != "1" ]]; then
  echo
  echo "RSYNC: pushing outputs to $RSYNC_DEST:$RSYNC_DEST_DIR"
  RSYNC_LOG_DIR="$OUT_ROOT/_logs/_rsync"
  mkdir -p "$RSYNC_LOG_DIR"
  RSYNC_TS="$(date +%Y%m%d_%H%M%S)"
  RSYNC_LOG="$RSYNC_LOG_DIR/rsync_${GROUP}__${WL}__${RSYNC_TS}.log"
  {
    echo "RSYNC_START $(date -Is) dest=${RSYNC_DEST}:${RSYNC_DEST_DIR}"
    echo "RSYNC_OPTS ${RSYNC_OPTS}"
  } >> "$RSYNC_LOG"
  SSH_PART=()
  if [[ -n "$RSYNC_SSH_KEY" ]]; then
    SSH_PART=(-e "ssh -i $RSYNC_SSH_KEY -o StrictHostKeyChecking=no")
  fi

  rsync $RSYNC_OPTS "${SSH_PART[@]}" \
    "$OUT_ROOT/$GROUP/$WL/" \
    "$RSYNC_DEST:$RSYNC_DEST_DIR/$GROUP/$WL/" \
    >> "$RSYNC_LOG" 2>&1
  RC=$?
  echo "RSYNC_DONE $(date -Is) rc=$RC" >> "$RSYNC_LOG"
  exit $RC
fi
