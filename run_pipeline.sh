#!/usr/bin/env bash
set -euo pipefail

CHECK_ONLY=0
if [[ "${1:-}" == "--check" ]]; then
  CHECK_ONLY=1
  shift
fi

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 [--check] <config.env>"
  echo
  echo "Example:"
  echo "  cp configs/pipeline.example.env configs/my_A3_ch04.env"
  echo "  $0 configs/my_A3_ch04.env"
  echo "  $0 --check configs/my_A3_ch04.env"
  exit 1
fi

CONFIG="$1"
[[ -f "$CONFIG" ]] || { echo "ERROR: config not found: $CONFIG" >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Ensure a modern python environment with tifffile / zarr is used if available
if [[ -x "/home/someshbalani/miniforge3/bin/python3" ]]; then
  export PATH="/home/someshbalani/miniforge3/bin:$PATH"
fi

# shellcheck disable=SC1090
source "$CONFIG"

PIPELINE_STARTED_AT="$(date -Is)"
PIPELINE_TS="$(date +%Y%m%d_%H%M%S)"
PIPELINE_LOG_DIR="${PIPELINE_LOG_DIR:-${LOG_ROOT:-${OUT_ROOT:-$SCRIPT_DIR}}/_logs/pipeline/${GROUP:-unknown}/${CH:-unknown}}"
PIPELINE_LOG_FILE="${PIPELINE_LOG_FILE:-$PIPELINE_LOG_DIR/pipeline_${PIPELINE_TS}.log}"
PIPELINE_MANIFEST="${PIPELINE_MANIFEST:-$PIPELINE_LOG_DIR/pipeline_${PIPELINE_TS}_manifest.json}"

if [[ "$CHECK_ONLY" != "1" && "${PIPELINE_LOG_ACTIVE:-0}" != "1" ]]; then
  mkdir -p "$PIPELINE_LOG_DIR"
  export PIPELINE_LOG_ACTIVE=1
  export PIPELINE_STARTED_AT PIPELINE_TS PIPELINE_LOG_DIR PIPELINE_LOG_FILE PIPELINE_MANIFEST
  "$0" "$CONFIG" 2>&1 | tee "$PIPELINE_LOG_FILE"
  exit "${PIPESTATUS[0]}"
fi

pipeline_status="FAILED"
write_manifest_on_exit() {
  local rc=$?
  local status="$pipeline_status"
  if [[ "$CHECK_ONLY" == "1" ]]; then
    status="CHECK"
  elif [[ "$rc" -eq 0 && "$pipeline_status" == "OK" ]]; then
    status="OK"
  fi
  if [[ "$CHECK_ONLY" != "1" || "${WRITE_CHECK_MANIFEST:-0}" == "1" ]]; then
    python3 "$SCRIPT_DIR/write_pipeline_manifest.py" \
      --out "$PIPELINE_MANIFEST" \
      --config "$CONFIG" \
      --status "$status" \
      --exit_code "$rc" \
      --started_at "$PIPELINE_STARTED_AT" \
      --finished_at "$(date -Is)" \
      --log "$PIPELINE_LOG_FILE" >/dev/null || true
  fi
}
trap write_manifest_on_exit EXIT

required() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    echo "ERROR: required config variable missing: $name" >&2
    exit 2
  fi
}

check_required() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    echo "ERROR: required config variable missing: $name" >&2
    return 1
  fi
  echo "OK config: $name=${!name}"
}

run_stage() {
  local name="$1"
  shift
  echo
  echo "===== $name ====="
  "$@"
}

check_path_file() {
  local label="$1"
  local path="$2"
  if [[ -f "$path" ]]; then
    echo "OK file: $label=$path"
  else
    echo "ERROR missing file: $label=$path" >&2
    return 1
  fi
}

check_path_dir() {
  local label="$1"
  local path="$2"
  if [[ -d "$path" ]]; then
    echo "OK dir: $label=$path"
  else
    echo "ERROR missing dir: $label=$path" >&2
    return 1
  fi
}

check_path_dir_or_parent() {
  local label="$1"
  local path="$2"
  if [[ -d "$path" ]]; then
    echo "OK dir: $label=$path"
  else
    local parent
    parent="$(dirname "$path")"
    if [[ -d "$parent" && -w "$parent" ]]; then
      echo "OK parent writable for $label=$path"
    else
      echo "ERROR missing/non-writable dir: $label=$path parent=$parent" >&2
      return 1
    fi
  fi
}

check_command_or_path() {
  local label="$1"
  local cmd="$2"
  if command -v "$cmd" >/dev/null 2>&1; then
    echo "OK command: $label=$cmd"
  elif [[ -x "$cmd" ]]; then
    echo "OK executable: $label=$cmd"
  else
    echo "ERROR missing executable: $label=$cmd" >&2
    return 1
  fi
}

check_python_module() {
  local module="$1"
  if python3 -c "import ${module}" >/dev/null 2>&1; then
    echo "OK python module: $module"
  else
    echo "ERROR missing python module: $module" >&2
    return 1
  fi
}

estimate_outputs() {
  local slices=$(( ${Z_END:-271} - ${Z_START:-1} + 1 ))
  echo "Plan summary:"
  echo "  group/channel: ${GROUP:-<unset>} ${CH:-<unset>}"
  echo "  slices       : ${Z_START:-1}..${Z_END:-271} ($slices)"
  echo "  image stitch : ${ENABLE_IMAGE_STITCH:-0}"
  echo "  mosaic mode  : ${MOSAIC_MODE:-off}"
  echo "  swc stitch   : ${ENABLE_SWC_STITCH:-0}"
  echo "  validate     : ${ENABLE_VALIDATE:-1}"
}

run_check() {
  local ok=0
  echo "Pipeline config check: $CONFIG"
  estimate_outputs
  check_required GROUP || ok=1
  check_required CH || ok=1
  if [[ "${ENABLE_IMAGE_STITCH:-0}" == "1" || "${ENABLE_SWC_STITCH:-0}" == "1" ]]; then
    check_required DATASET_XML || ok=1
  fi
  if [[ -n "${DATASET_XML:-}" ]]; then
    check_path_file DATASET_XML "$DATASET_XML" || ok=1
  fi
  check_python_module numpy || ok=1
  check_python_module tifffile || ok=1
  if [[ "${ENABLE_IMAGE_STITCH:-0}" == "1" || ( "${MOSAIC_MODE:-off}" != "off" && "${MOSAIC_WRITE_JP2:-1}" == "1" ) ]]; then
    check_command_or_path kdu_compress "${KDU:-/usr/local/bin/kdu_compress}" || ok=1
  fi

  if [[ "${ENABLE_IMAGE_STITCH:-0}" == "1" ]]; then
    check_required INPUT_ROOT || ok=1
    check_required OUT_ROOT || ok=1
    if [[ "${INPUT_ROOT:-}" == s3://* ]]; then
      echo "OK input root is S3/MinIO: $INPUT_ROOT"
      check_python_module boto3 || ok=1
    elif [[ -n "${INPUT_ROOT:-}" ]]; then
      check_path_dir INPUT_ROOT "$INPUT_ROOT" || ok=1
    fi
    if [[ -n "${OUT_ROOT:-}" ]]; then
      check_path_dir_or_parent OUT_ROOT "$OUT_ROOT" || ok=1
      check_path_dir_or_parent WORK_ROOT "${WORK_ROOT:-${OUT_ROOT}/_zslice_work}" || ok=1
      check_path_dir_or_parent TMP_ROOT "${TMP_ROOT:-${OUT_ROOT}/_zslice_tmp}" || ok=1
    fi
  fi

  if [[ "${MOSAIC_MODE:-off}" != "off" ]]; then
    check_required OUT_ROOT || ok=1
    [[ -n "${OUT_ROOT:-}" ]] && check_path_dir_or_parent OUT_ROOT "$OUT_ROOT" || ok=1
    if [[ "${MOSAIC_MODE:-off}" == "on" || "${MOSAIC_MODE:-off}" == "auto" ]]; then
      check_path_dir_or_parent MOSAIC_OUT_ROOT "${MOSAIC_OUT_ROOT:-${OUT_ROOT}/mosaic_corrected}" || ok=1
    fi
  fi

  if [[ "${ENABLE_SWC_STITCH:-0}" == "1" ]]; then
    local b_in="${BARCODE_INPUT_DIR:-${SWC_INPUT_DIR:-}}"
    if [[ -z "$b_in" ]]; then
      echo "ERROR missing required setting: SWC_INPUT_DIR or BARCODE_INPUT_DIR" >&2
      ok=1
    else
      check_path_dir SWC_INPUT_DIR "$b_in" || ok=1
    fi
    check_path_dir_or_parent SWC_SLICE_DIR "${SWC_SLICE_DIR:-${SWC_OUT_DIR:-${OUT_ROOT}/swc_stitched}/slices}" || ok=1
  fi

  if [[ "$ok" -ne 0 ]]; then
    echo "CHECK FAILED" >&2
    return 1
  fi
  echo "CHECK OK"
}

slice_tag() {
  printf "slice%04d" "$1"
}

make_slice_list() {
  local out="$1"
  local spec="${MOSAIC_QC_SLICES:-}"
  : > "$out"
  if [[ -n "$spec" ]]; then
    IFS=',' read -r -a slices <<< "$spec"
    for z in "${slices[@]}"; do
      z="${z//[[:space:]]/}"
      [[ -n "$z" ]] && echo "$z" >> "$out"
    done
  else
    echo "${Z_START:-1}" >> "$out"
    echo "$(( (${Z_START:-1} + ${Z_END:-271}) / 2 ))" >> "$out"
    echo "${Z_END:-271}" >> "$out"
  fi
}

build_tif_list() {
  local out="$1"
  local root="${2:-$OUT_ROOT}"
  local tiff_dir="$root/$GROUP/TIFF"
  [[ -d "$tiff_dir" ]] || { echo "ERROR: missing TIFF dir: $tiff_dir" >&2; exit 3; }
  : > "$out"
  while IFS= read -r tif; do
    local base slice slice_num
    base="$(basename "$tif")"
    slice="$(sed -nE 's/.*slice([0-9]{4}).*/\1/p' <<< "$base")"
    if [[ -n "$slice" ]]; then
      slice_num=$((10#$slice))
      if [[ -n "${Z_START:-}" && "$slice_num" -lt "$Z_START" ]]; then
        continue
      fi
      if [[ -n "${Z_END:-}" && "$slice_num" -gt "$Z_END" ]]; then
        continue
      fi
    fi
    printf '%s\n' "$tif" >> "$out"
  done < <(find "$tiff_dir" -maxdepth 1 -type f -name "*_${CH}_*_stitched.tif" | sort)
  if [[ ! -s "$out" ]]; then
    echo "ERROR: no TIFFs found for $GROUP $CH under $tiff_dir in Z range ${Z_START:-<any>}..${Z_END:-<any>}" >&2
    exit 3
  fi
}

build_qc_tif_list() {
  local out="$1"
  local all_tifs="$2"
  local slice_list="$3"
  : > "$out"
  while IFS= read -r z; do
    local tag
    tag="$(slice_tag "$z")"
    local match
    match="$(grep "_${tag}_" "$all_tifs" | head -n 1 || true)"
    if [[ -n "$match" ]]; then
      echo "$match" >> "$out"
    else
      echo "WARN: no QC TIFF found for $tag" >&2
    fi
  done < "$slice_list"
  if [[ ! -s "$out" ]]; then
    echo "WARN: no requested QC TIFFs found in active Z range; using first/middle/last available TIFFs" >&2
    mapfile -t available_tifs < "$all_tifs"
    local count="${#available_tifs[@]}"
    if [[ "$count" -eq 0 ]]; then
      echo "ERROR: no QC TIFFs selected" >&2
      exit 3
    fi
    printf '%s\n' "${available_tifs[0]}" >> "$out"
    if [[ "$count" -gt 2 ]]; then
      local mid=$((count / 2))
      printf '%s\n' "${available_tifs[$mid]}" >> "$out"
    fi
    if [[ "$count" -gt 1 ]]; then
      local last=$((count - 1))
      printf '%s\n' "${available_tifs[$last]}" >> "$out"
    fi
    sort -u "$out" -o "$out"
  fi
}

run_image_stitch() {
  required INPUT_ROOT
  required OUT_ROOT
  required GROUP
  required CH
  required DATASET_XML
  mkdir -p "$OUT_ROOT"

  export JOBS="${JOBS:-1}"
  export KDU_THREADS="${KDU_THREADS:-8}"
  export Z_START="${Z_START:-1}"
  export Z_END="${Z_END:-271}"
  export DRY_RUN="${DRY_RUN:-0}"
  export OVERWRITE="${OVERWRITE:-0}"
  export XML_CHANNEL="${XML_CHANNEL:-0}"
  export FORCE_OFFSET="${FORCE_OFFSET:-0}"
  export OVERLAP="${OVERLAP:-max}"
  export FEATHER_PX="${FEATHER_PX:-200}"
  export FLATFIELD_PROFILE="${FLATFIELD_PROFILE:-}"
  export SLICES="${SLICES:-}"
  export TILE_CROP="${TILE_CROP:-}"
  export DIRECT_FROM_STACKS="${DIRECT_FROM_STACKS:-1}"
  export RETRIES="${RETRIES:-10}"
  export BACKOFF="${BACKOFF:-0.5}"
  export PAGE_TIMEOUT="${PAGE_TIMEOUT:-60}"
  export SKIP_EXISTING_TILES="${SKIP_EXISTING_TILES:-0}"
  export LOG_ROOT="${LOG_ROOT:-$OUT_ROOT}"
  export WORK_ROOT="${WORK_ROOT:-$OUT_ROOT/_zslice_work}"
  export TMP_ROOT="${TMP_ROOT:-$OUT_ROOT/_zslice_tmp}"
  export INPUT_SUBDIR="${INPUT_SUBDIR:-}"
  export OUTPUT_LAYOUT="${OUTPUT_LAYOUT:-stitched_outputs}"
  export KEEP_TIFF="${KEEP_TIFF:-1}"
  export RSYNC_EACH="${RSYNC_EACH:-0}"

  "$SCRIPT_DIR/run_zpipeline.sh" \
    "$INPUT_ROOT" \
    "$OUT_ROOT" \
    "$GROUP" \
    "$CH" \
    "$DATASET_XML"
}

run_mosaic_assess() {
  required OUT_ROOT
  required GROUP
  required CH

  local tmp_dir="${TMPDIR:-/tmp}"
  local all_tifs qc_slices qc_tifs report
  all_tifs="$(mktemp -p "$tmp_dir" mosaic_all_tifs.XXXXXX)"
  qc_slices="$(mktemp -p "$tmp_dir" mosaic_qc_slices.XXXXXX)"
  qc_tifs="$(mktemp -p "$tmp_dir" mosaic_qc_tifs.XXXXXX)"
  report="${MOSAIC_QC_REPORT:-${OUT_ROOT}/_logs/pipeline/${GROUP}/${CH}/mosaic_assessment.txt}"
  mkdir -p "$(dirname "$report")"
  trap "rm -f '$all_tifs' '$qc_slices' '$qc_tifs'" RETURN

  build_tif_list "$all_tifs" "$OUT_ROOT"
  make_slice_list "$qc_slices"
  build_qc_tif_list "$qc_tifs" "$all_tifs" "$qc_slices"

  local mosaic_bool_args=()
  if [[ "${MOSAIC_INCLUDE_ZERO:-0}" == "1" ]]; then
    mosaic_bool_args+=(--include_zero)
  fi
  if [[ "${MOSAIC_NORMALIZE_FACTOR:-0}" == "1" ]]; then
    mosaic_bool_args+=(--normalize_factor)
  fi

  python3 "$SCRIPT_DIR/assess_mosaic_correction_need.py" \
    --list "$qc_tifs" \
    --sigma_x "${MOSAIC_SIGMA_X:-454}" \
    --sigma_y "${MOSAIC_SIGMA_Y:-454}" \
    --min_factor "${MOSAIC_MIN_FACTOR:-0.5}" \
    --max_factor "${MOSAIC_MAX_FACTOR:-2.0}" \
    --eps_mode "${MOSAIC_EPS_MODE:-max}" \
    "${mosaic_bool_args[@]}" \
    | tee "$report"
}

mosaic_recommended() {
  local report="${MOSAIC_QC_REPORT:-${OUT_ROOT}/_logs/pipeline/${GROUP}/${CH}/mosaic_assessment.txt}"
  [[ -f "$report" ]] && grep -q "MOSAIC_CORRECTION_RECOMMENDED=YES" "$report"
}

run_mosaic_correct() {
  required OUT_ROOT
  required GROUP
  required CH

  local tmp_dir="${TMPDIR:-/tmp}"
  local all_tifs
  all_tifs="$(mktemp -p "$tmp_dir" mosaic_model_tifs.XXXXXX)"
  trap "rm -f '$all_tifs'" RETURN
  build_tif_list "$all_tifs" "$OUT_ROOT"
  local tif_count total_bytes
  tif_count="$(wc -l < "$all_tifs" | tr -d ' ')"
  total_bytes="$(python3 - "$all_tifs" <<'PY'
import os, sys
total = 0
with open(sys.argv[1], "r", encoding="utf-8") as f:
    for line in f:
        p = line.strip()
        if p:
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
print(total)
PY
)"
  echo "Mosaic correction input TIFFs: $tif_count"
  echo "Approx source TIFF bytes     : $total_bytes"
  echo "Expect similar TIFF storage under: ${MOSAIC_OUT_ROOT:-${OUT_ROOT}/mosaic_corrected}"

  mkdir -p "$(dirname "${MOSAIC_MODEL_NPZ:-${OUT_ROOT}/mosaic_corrected/${GROUP}/${GROUP}_${CH}_model.npz}")"
  MOSAIC_MODEL_NPZ="${MOSAIC_MODEL_NPZ:-${OUT_ROOT}/mosaic_corrected/${GROUP}/${GROUP}_${CH}_model.npz}"
  MOSAIC_OUT_ROOT="${MOSAIC_OUT_ROOT:-${OUT_ROOT}/mosaic_corrected}"

  local mosaic_bool_args=()
  if [[ "${MOSAIC_INCLUDE_ZERO:-0}" == "1" ]]; then
    mosaic_bool_args+=(--include_zero)
  fi
  if [[ "${MOSAIC_NORMALIZE_FACTOR:-0}" == "1" ]]; then
    mosaic_bool_args+=(--normalize_factor)
  fi

  if [[ "${MOSAIC_OVERWRITE_MODEL:-${OVERWRITE:-0}}" == "1" || ! -f "$MOSAIC_MODEL_NPZ" ]]; then
    python3 "$SCRIPT_DIR/build_mosaic_correction_model.py" \
      --list "$all_tifs" \
      --out "$MOSAIC_MODEL_NPZ" \
      --sigma_x "${MOSAIC_SIGMA_X:-454}" \
      --sigma_y "${MOSAIC_SIGMA_Y:-454}" \
      --min_factor "${MOSAIC_MIN_FACTOR:-0.5}" \
      --max_factor "${MOSAIC_MAX_FACTOR:-2.0}" \
      --eps_mode "${MOSAIC_EPS_MODE:-max}" \
      "${mosaic_bool_args[@]}"
  else
    echo "Using existing mosaic model: $MOSAIC_MODEL_NPZ"
  fi

  CH="$CH" \
  OUT_ROOT="$MOSAIC_OUT_ROOT" \
  MOSAIC_MODEL_NPZ="$MOSAIC_MODEL_NPZ" \
  WRITE_JP2="${MOSAIC_WRITE_JP2:-1}" \
  KEEP_TIFF="${MOSAIC_KEEP_TIFF:-1}" \
  OVERWRITE="${MOSAIC_OVERWRITE_OUTPUTS:-${OVERWRITE:-0}}" \
  JOBS="${MOSAIC_JOBS:-1}" \
  KDU_THREADS="${MOSAIC_KDU_THREADS:-8}" \
  MOSAIC_SIGMA_X="${MOSAIC_SIGMA_X:-454}" \
  MOSAIC_SIGMA_Y="${MOSAIC_SIGMA_Y:-454}" \
  MOSAIC_MIN_FACTOR="${MOSAIC_MIN_FACTOR:-0.5}" \
  MOSAIC_MAX_FACTOR="${MOSAIC_MAX_FACTOR:-2.0}" \
  MOSAIC_EPS_MODE="${MOSAIC_EPS_MODE:-max}" \
  MOSAIC_INCLUDE_ZERO="${MOSAIC_INCLUDE_ZERO:-0}" \
  MOSAIC_NORMALIZE_FACTOR="${MOSAIC_NORMALIZE_FACTOR:-0}" \
  "$SCRIPT_DIR/run_mosaic_correction_existing_tifs.sh" "$OUT_ROOT" "$GROUP"
}

run_swc_stitch() {
  local barcode_input="${BARCODE_INPUT_DIR:-${SWC_INPUT_DIR:-}}"
  required DATASET_XML

  if [[ -z "$barcode_input" ]]; then
    echo "ERROR: provide SWC_INPUT_DIR or BARCODE_INPUT_DIR" >&2
    exit 2
  fi

  local swc_slice_dir="${SWC_SLICE_DIR:-${SWC_OUT_DIR:-${OUT_ROOT}/swc_stitched}/slices}"
  mkdir -p "$swc_slice_dir"

  # Check if input directory contains Parquet barcode spots or legacy SWC files
  if ls "$barcode_input"/Position*.parquet >/dev/null 2>&1 || ls "$barcode_input"/*/Position*.parquet >/dev/null 2>&1; then
    local parquet_slice_dir="${BARCODE_PARQUET_DIR:-${OUT_ROOT}/spatial_parquet/slices}"
    mkdir -p "$parquet_slice_dir"
    echo "Stitching barcode spots from Parquet ($barcode_input)..."
    local bcmd=(
      python3 "$SCRIPT_DIR/stitch_barcodes.py"
      --barcode_dir "$barcode_input"
      --xml "$DATASET_XML"
      --xml_channel "${XML_CHANNEL:-0}"
      --position_base "${SWC_POSITION_BASE:-1}"
      --tile_crop "${TILE_CROP:-56,2720,0,2492}"
      --z_start "${Z_START:-1}"
      --z_end "${Z_END:-201}"
      --slice_prefix "${GROUP}_${CH}"
      --out_swc_dir "$swc_slice_dir"
      --out_parquet_dir "$parquet_slice_dir"
      --workers "${BARCODE_WORKERS:-16}"
    )
    "${bcmd[@]}"
  else
    local cmd=(
      python3 "$SCRIPT_DIR/stitch_swc.py"
      --swc_dir "$barcode_input"
      --xml "$DATASET_XML"
      --pattern "${SWC_PATTERN:-Position*_scaled.swc}"
      --xml_channel "${XML_CHANNEL:-0}"
      --position_base "${SWC_POSITION_BASE:-1}"
      --origin "${SWC_ORIGIN:-all_tiles}"
      --placement "${SWC_PLACEMENT:-integer}"
      --scale_x "${SWC_SCALE_X:-1}"
      --scale_y "${SWC_SCALE_Y:-1}"
      --scale_z "${SWC_SCALE_Z:-1}"
      --scale_radius "${SWC_SCALE_RADIUS:-${SWC_SCALE_X:-1}}"
      --split_z_dir "$swc_slice_dir"
      --z_start "${Z_START:-1}"
      --z_end "${Z_END:-271}"
      --z_to_slice "${SWC_Z_TO_SLICE:-round}"
      --z_offset "${SWC_Z_OFFSET:-0}"
      --slice_prefix "${GROUP}_${CH}"
    )
    if [[ "${SWC_APPLY_Z_TRANSFORM:-0}" == "1" ]]; then
      cmd+=(--apply_z_transform)
    fi
    "${cmd[@]}"
  fi
}

run_validate() {
  local validate_args=()
  local optional_args=()
  local expected_slices="${EXPECTED_SLICES:-$(( ${Z_END:-271} - ${Z_START:-1} + 1 ))}"
  if [[ "${ENABLE_IMAGE_STITCH:-0}" == "1" ]]; then
    validate_args+=(--require_jp2)
    if [[ "${KEEP_TIFF:-1}" == "1" ]]; then
      validate_args+=(--require_tiff)
    fi
  fi
  if [[ "${MOSAIC_MODE:-off}" == "on" ]]; then
    validate_args+=(--require_mosaic)
  fi
  if [[ "${ENABLE_SWC_STITCH:-0}" == "1" ]]; then
    validate_args+=(--require_swc)
  fi
  if [[ -n "${MOSAIC_OUT_ROOT:-}" ]]; then
    optional_args+=(--mosaic_root "$MOSAIC_OUT_ROOT")
  fi
  if [[ -n "${SWC_SLICE_DIR:-}" ]]; then
    optional_args+=(--swc_slice_dir "$SWC_SLICE_DIR")
  fi

  python3 "$SCRIPT_DIR/check_pipeline_outputs.py" \
    --out_root "$OUT_ROOT" \
    --group "$GROUP" \
    --ch "$CH" \
    --expected_slices "$expected_slices" \
    --z_start "${Z_START:-1}" \
    --z_end "${Z_END:-${EXPECTED_SLICES:-201}}" \
    "${optional_args[@]}" \
    "${validate_args[@]}"
}

echo "Pipeline config : $CONFIG"
echo "Group/channel   : ${GROUP:-<unset>} ${CH:-<unset>}"
echo "Stages          : image=${ENABLE_IMAGE_STITCH:-0} mosaic=${MOSAIC_MODE:-off} swc=${ENABLE_SWC_STITCH:-0} validate=${ENABLE_VALIDATE:-1}"

if [[ "$CHECK_ONLY" == "1" ]]; then
  run_check
  pipeline_status="OK"
  exit 0
fi

if [[ "${ENABLE_IMAGE_STITCH:-0}" == "1" ]]; then
  run_stage "image stitching" run_image_stitch
fi

case "${MOSAIC_MODE:-off}" in
  off)
    echo
    echo "===== mosaic correction ====="
    echo "Skipped (MOSAIC_MODE=off)"
    ;;
  assess)
    run_stage "mosaic assessment" run_mosaic_assess
    ;;
  auto)
    run_stage "mosaic assessment" run_mosaic_assess
    if mosaic_recommended; then
      run_stage "mosaic correction" run_mosaic_correct
    else
      echo "Mosaic correction skipped: assessment did not recommend it."
    fi
    ;;
  on)
    run_stage "mosaic correction" run_mosaic_correct
    ;;
  *)
    echo "ERROR: unknown MOSAIC_MODE=${MOSAIC_MODE}" >&2
    exit 2
    ;;
esac

if [[ "${ENABLE_SWC_STITCH:-0}" == "1" ]]; then
  run_stage "SWC stitching" run_swc_stitch
fi

if [[ "${ENABLE_VALIDATE:-1}" == "1" && "${DRY_RUN:-0}" != "1" ]]; then
  run_stage "validation" run_validate
elif [[ "${DRY_RUN:-0}" == "1" ]]; then
  echo
  echo "===== validation ====="
  echo "Skipped validation (DRY_RUN=1)"
fi

echo
echo "PIPELINE DONE"
pipeline_status="OK"
