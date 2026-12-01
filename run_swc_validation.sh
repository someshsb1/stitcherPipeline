#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <config.env>" >&2
  exit 1
fi

CONFIG="$1"
[[ -f "$CONFIG" ]] || { echo "ERROR: config not found: $CONFIG" >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# shellcheck disable=SC1090
source "$CONFIG"

required() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    echo "ERROR: required config variable missing: $name" >&2
    exit 2
  fi
}

required DATASET_XML
required SWC_INPUT_DIR

swc_slice_dir="${SWC_SLICE_DIR:-${SWC_OUT_DIR:-./swc_stitched}/slices}"
expected_slices="$(( ${Z_END:-271} - ${Z_START:-1} + 1 ))"
slice_prefix="${GROUP}_${CH}"
scale_radius="${SWC_SCALE_RADIUS:-${SWC_SCALE_X:-1}}"

echo "Config        : $CONFIG"
echo "Source SWCs   : $SWC_INPUT_DIR"
echo "SWC pattern   : ${SWC_PATTERN:-*final_scaled.swc}"
echo "Slice outputs : $swc_slice_dir"
echo "XML/channel   : $DATASET_XML / ${XML_CHANNEL:-0}"
echo

python3 "$SCRIPT_DIR/check_pipeline_outputs.py" \
  --out_root "${OUT_ROOT:-.}" \
  --group "${GROUP:-unknown}" \
  --ch "${CH:-unknown}" \
  --expected_slices "$expected_slices" \
  --swc_slice_dir "$swc_slice_dir" \
  --require_swc

echo

python3 "$SCRIPT_DIR/validate_swc_stitch.py" \
  --swc_dir "$SWC_INPUT_DIR" \
  --slice_dir "$swc_slice_dir" \
  --xml "$DATASET_XML" \
  --pattern "${SWC_PATTERN:-*final_scaled.swc}" \
  --slice_pattern "${slice_prefix}_slice*.swc" \
  --xml_channel "${XML_CHANNEL:-0}" \
  --position_base "${SWC_POSITION_BASE:-1}" \
  --origin "${SWC_ORIGIN:-all_tiles}" \
  --placement "${SWC_PLACEMENT:-integer}" \
  --scale_x "${SWC_SCALE_X:-1}" \
  --scale_y "${SWC_SCALE_Y:-1}" \
  --scale_z "${SWC_SCALE_Z:-1}" \
  --scale_radius "$scale_radius" \
  --z_start "${Z_START:-1}" \
  --z_end "${Z_END:-271}" \
  --z_to_slice "${SWC_Z_TO_SLICE:-round}" \
  --z_offset "${SWC_Z_OFFSET:-0}"

