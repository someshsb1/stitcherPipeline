#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <STITCHED_OUTPUTS_ROOT> [GROUP ...]"
  echo
  echo "Example:"
  echo "  $0 /path/to/stitched_outputs A2 A3 A4"
  echo
  echo "Optional env:"
  echo "  CH=ch04                         # only process one channel"
  echo "  Z_START=1 Z_END=271             # only process slice range"
  echo "  OUT_ROOT=/path/corrected_outputs # default: <root>/mosaic_corrected"
  echo "  WRITE_JP2=1                     # default: 1"
  echo "  KEEP_TIFF=1                     # default: 1"
  echo "  OVERWRITE=1                     # default: 0"
  echo "  JOBS=2                          # default: 1"
  echo "  KDU_THREADS=8                   # default: 8"
  echo "  MOSAIC_MODEL_NPZ=/path/model.npz # apply precomputed correction model"
  echo "  SAVE_PROFILES=1                 # save per-slice profile/factor npz files"
  exit 1
fi

ROOT="$(realpath "$1")"
shift || true

if [[ $# -gt 0 ]]; then
  TARGET_GROUPS=("$@")
else
  TARGET_GROUPS=()
  while IFS= read -r d; do
    TARGET_GROUPS+=("$(basename "$(dirname "$d")")")
  done < <(find "$ROOT" -mindepth 2 -maxdepth 2 -type d -name TIFF | sort)
  if [[ "${#TARGET_GROUPS[@]}" -eq 0 ]]; then
    echo "ERROR: no <GROUP>/TIFF directories found under $ROOT" >&2
    exit 2
  fi
fi

OUT_ROOT="${OUT_ROOT:-$ROOT/mosaic_corrected}"
WRITE_JP2="${WRITE_JP2:-1}"
KEEP_TIFF="${KEEP_TIFF:-1}"
OVERWRITE="${OVERWRITE:-0}"
JOBS="${JOBS:-1}"
KDU_THREADS="${KDU_THREADS:-8}"
TMP_ROOT="${TMP_ROOT:-/tmp/_mosaic_correct}"
mkdir -p "$OUT_ROOT" "$TMP_ROOT"

if [[ -z "${CH:-}" && -n "${MOSAIC_MODEL_NPZ:-}" ]]; then
  model_base="$(basename "$MOSAIC_MODEL_NPZ")"
  if [[ "$model_base" =~ (ch[0-9]+) ]]; then
    CH="${BASH_REMATCH[1]}"
    echo "INFO: inferred CH=$CH from MOSAIC_MODEL_NPZ=$model_base"
  elif [[ "${ALLOW_ALL_CHANNELS:-0}" != "1" ]]; then
    echo "ERROR: MOSAIC_MODEL_NPZ is set but CH is unset and channel could not be inferred from model filename: $model_base" >&2
    echo "Set CH=chNN explicitly, or set ALLOW_ALL_CHANNELS=1 if this model is intentionally channel-agnostic." >&2
    exit 2
  fi
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIST="$(mktemp -p "${TMPDIR:-/tmp}" mosaic_tifs.XXXXXX)"
trap 'rm -f "$LIST"' EXIT

for group in "${TARGET_GROUPS[@]}"; do
  tiff_dir="$ROOT/$group/TIFF"
  if [[ ! -d "$tiff_dir" ]]; then
    echo "WARN: missing TIFF dir: $tiff_dir" >&2
    continue
  fi
  while IFS= read -r tif; do
    base="$(basename "$tif")"
    if [[ -n "${CH:-}" && "$base" != *"_${CH}_"* ]]; then
      continue
    fi
    if [[ -n "${Z_START:-}" || -n "${Z_END:-}" ]]; then
      slice="$(sed -nE 's/.*slice([0-9]{4}).*/\1/p' <<< "$base")"
      if [[ -z "$slice" ]]; then
        continue
      fi
      slice_num=$((10#$slice))
      if [[ -n "${Z_START:-}" && "$slice_num" -lt "$Z_START" ]]; then
        continue
      fi
      if [[ -n "${Z_END:-}" && "$slice_num" -gt "$Z_END" ]]; then
        continue
      fi
    fi
    printf '%s\t%s\n' "$group" "$tif" >> "$LIST"
  done < <(find "$tiff_dir" -maxdepth 1 -type f \( -name '*.tif' -o -name '*.tiff' \) | sort)
done

total="$(wc -l < "$LIST" | tr -d ' ')"
if [[ "$total" == "0" ]]; then
  echo "ERROR: no TIFFs matched under $ROOT" >&2
  exit 2
fi

echo "Input root : $ROOT"
echo "Out root   : $OUT_ROOT"
echo "Groups     : ${TARGET_GROUPS[*]}"
echo "Matched    : $total TIFFs"
echo "CH filter  : ${CH:-<all>}"
echo "WRITE_JP2  : $WRITE_JP2"
echo "KEEP_TIFF  : $KEEP_TIFF"
echo "JOBS       : $JOBS"
echo

run_one() {
  local group="$1"
  local tif="$2"
  local base stem ch out_tif out_jp2 profile_npz out_group_tiff out_group_jp2
  base="$(basename "$tif")"
  stem="${base%.*}"

  ch="unknown"
  if [[ "$base" =~ _(ch[0-9]+)_ ]]; then
    ch="${BASH_REMATCH[1]}"
  fi

  out_group_tiff="$OUT_ROOT/$group/TIFF"
  out_group_jp2="$OUT_ROOT/$group/JP2"
  mkdir -p "$out_group_tiff" "$out_group_jp2"

  out_tif="$out_group_tiff/${stem}_mosaic_corrected.tif"
  out_jp2="$out_group_jp2/${stem}_mosaic_corrected.jp2"
  profile_npz="$out_group_tiff/${stem}_mosaic_profiles.npz"

  if [[ "$OVERWRITE" != "1" ]]; then
    if [[ "$WRITE_JP2" == "1" && -f "$out_jp2" ]]; then
      echo "SKIP exists: $out_jp2"
      return 0
    fi
    if [[ "$WRITE_JP2" != "1" && -f "$out_tif" ]]; then
      echo "SKIP exists: $out_tif"
      return 0
    fi
  fi

  echo "CORRECT $group $ch $base"
  local model_args=()
  local zero_args=()
  local profile_args=()
  if [[ -n "${MOSAIC_MODEL_NPZ:-}" ]]; then
    model_args=(--profiles_in "$MOSAIC_MODEL_NPZ")
  fi
  if [[ "${MOSAIC_INCLUDE_ZERO:-0}" == "1" ]]; then
    zero_args=(--include_zero)
  fi
  if [[ "${SAVE_PROFILES:-0}" == "1" ]]; then
    profile_args=(--profiles_out "$profile_npz")
  fi
  local normalize_args=()
  if [[ "${MOSAIC_NORMALIZE_FACTOR:-0}" == "1" ]]; then
    normalize_args=(--normalize_factor)
  fi
  python3 "$SCRIPT_DIR/correct_mosaic_tif.py" \
    "$tif" \
    "$out_tif" \
    --sigma_x "${MOSAIC_SIGMA_X:-454}" \
    --sigma_y "${MOSAIC_SIGMA_Y:-454}" \
    --chunk_rows "${MOSAIC_CHUNK_ROWS:-256}" \
    --min_factor "${MOSAIC_MIN_FACTOR:-0.5}" \
    --max_factor "${MOSAIC_MAX_FACTOR:-2.0}" \
    --eps_mode "${MOSAIC_EPS_MODE:-max}" \
    "${profile_args[@]}" \
    "${model_args[@]}" \
    "${zero_args[@]}" \
    "${normalize_args[@]}"

  if [[ "$WRITE_JP2" == "1" ]]; then
    local tmp_jp2="${out_jp2}.tmp.jp2"
    rm -f "$tmp_jp2"
    "$SCRIPT_DIR/stitchTIF_JP2.sh" "$out_tif" "$tmp_jp2" "$KDU_THREADS"
    mv -f "$tmp_jp2" "$out_jp2"
  fi

  if [[ "$KEEP_TIFF" != "1" ]]; then
    rm -f "$out_tif"
  fi
}

export -f run_one
export OUT_ROOT WRITE_JP2 KEEP_TIFF OVERWRITE KDU_THREADS SCRIPT_DIR
export MOSAIC_SIGMA_X MOSAIC_SIGMA_Y MOSAIC_CHUNK_ROWS MOSAIC_MIN_FACTOR MOSAIC_MAX_FACTOR
export MOSAIC_INCLUDE_ZERO MOSAIC_MODEL_NPZ MOSAIC_EPS_MODE MOSAIC_NORMALIZE_FACTOR SAVE_PROFILES

xargs -P "$JOBS" -n 2 bash -lc 'run_one "$1" "$2"' _ < "$LIST"

echo
echo "DONE. Corrected outputs under: $OUT_ROOT"
