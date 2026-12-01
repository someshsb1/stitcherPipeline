# BigStitcher Slice Pipeline

This repository provides a configurable pipeline for BigStitcher-based section stitching workflows:

- stitch multi-page TIFF tile stacks into one TIFF/JP2 mosaic per Z slice
- optionally assess and apply mosaic intensity correction
- stitch per-tile SWC detections into the stitched image coordinate frame
- validate image, mosaic-corrected, and SWC outputs

The repo still includes convenience scripts for the original A2/A3/A4 dataset, but the publishable entrypoint is config-driven:

```bash
./run_pipeline.sh configs/my_dataset.env
```

## Requirements

Python:

```bash
python3 -m venv ~/venv-stitch
source ~/venv-stitch/bin/activate
pip install -r requirements.txt
```

External tools:

- `kdu_compress` from Kakadu for JP2 writing
- BigStitcher XML registration files
- TIFF stacks accessible from a normal filesystem or S3/MinIO

Make scripts executable:

```bash
chmod +x *.sh *.py
```

## Quick Start

Copy the example config:

```bash
cp configs/pipeline.example.env configs/my_A3_ch04.env
$EDITOR configs/my_A3_ch04.env
```

For a smaller starting point:

```bash
cp configs/minimal.env.example configs/my_A3_ch04.env
$EDITOR configs/my_A3_ch04.env
```

At minimum set:

```bash
GROUP=A3
CH=ch04
DATASET_XML=/absolute/path/to/dataset.xml
INPUT_ROOT=/absolute/path/to/raw_dataset_root
OUT_ROOT=/absolute/path/to/stitched_outputs
LOG_ROOT=/absolute/path/to/logs
Z_START=1
Z_END=271
```

Run:

```bash
./run_pipeline.sh configs/my_A3_ch04.env
```

Before running real work, validate the config and planned stages:

```bash
./run_pipeline.sh --check configs/my_A3_ch04.env
```

Pipeline logs and manifests are written under:

```text
<LOG_ROOT>/_logs/pipeline/<GROUP>/<CH>/
```

Each run writes:

```text
pipeline_YYYYmmdd_HHMMSS.log
pipeline_YYYYmmdd_HHMMSS_manifest.json
```

Run lightweight local smoke tests after setup or before publishing changes:

```bash
./run_smoke_tests.sh
```

The smoke test creates a tiny synthetic TIFF, applies mosaic correction, and checks the output validator. It skips cleanly if Python dependencies are not installed.

## Pipeline Stages

Stages are controlled by the config file.

### 1. Image Stitching

Enable:

```bash
ENABLE_IMAGE_STITCH=1
```

This calls `run_zpipeline.sh`, which launches one `zslice_worker.py` job per Z slice. Each worker:

1. finds source TIFF stacks
2. reads the requested Z page
3. applies BigStitcher tile transforms via `stitcher.py`
4. writes a stitched TIFF
5. compresses the TIFF to JP2 using `stitchTIF_JP2.sh`

Outputs:

```text
<OUT_ROOT>/<GROUP>/TIFF/<GROUP>_<CH>_slice####_stitched.tif
<OUT_ROOT>/<GROUP>/JP2/<GROUP>_<CH>_slice####_stitched.jp2
```

Useful config:

```bash
INPUT_SUBDIR=round1
KEEP_TIFF=1
DIRECT_FROM_STACKS=1
JOBS=1
KDU_THREADS=8
WORK_ROOT=/tmp/_zslice_work
TMP_ROOT=/tmp/_zslice_tmp
OVERWRITE=0
```

### 2. Mosaic Correction Assessment

Mosaic correction is optional. The recommended workflow is to stitch representative slices, assess whether correction is needed, then decide whether to run correction.

Modes:

```bash
MOSAIC_MODE=off     # skip
MOSAIC_MODE=assess  # QC only
MOSAIC_MODE=auto    # QC, then correct only if recommended
MOSAIC_MODE=on      # always build/apply correction model
```

Assessment uses `assess_mosaic_correction_need.py` on representative stitched TIFFs. Configure sampled slices:

```bash
MOSAIC_QC_SLICES=1,50,100,150,200,271
```

The report is written to:

```text
<OUT_ROOT>/_logs/pipeline/<GROUP>/<CH>/mosaic_assessment.txt
```

It ends with:

```text
MOSAIC_CORRECTION_RECOMMENDED=YES
```

or:

```text
MOSAIC_CORRECTION_RECOMMENDED=NO
```

### 3. Mosaic Correction

When enabled, the pipeline:

1. builds a correction model from all stitched TIFF slices for the group/channel using `build_mosaic_correction_model.py`
2. applies that model to each already stitched TIFF using `run_mosaic_correction_existing_tifs.sh`
3. writes corrected TIFF/JP2 outputs without modifying originals

Outputs:

```text
<MOSAIC_OUT_ROOT>/<GROUP>/TIFF/*_mosaic_corrected.tif
<MOSAIC_OUT_ROOT>/<GROUP>/JP2/*_mosaic_corrected.jp2
```

Corrected TIFFs are written through temporary files and moved into place only after a successful write. JP2 outputs produced by `run_mosaic_correction_existing_tifs.sh` use the same temp-then-move pattern.

Typical config:

```bash
MOSAIC_MODE=auto
MOSAIC_OUT_ROOT=${OUT_ROOT}/mosaic_corrected
MOSAIC_MODEL_NPZ=${MOSAIC_OUT_ROOT}/${GROUP}/${GROUP}_${CH}_model.npz
MOSAIC_SIGMA_X=454
MOSAIC_SIGMA_Y=454
MOSAIC_MIN_FACTOR=0.5
MOSAIC_MAX_FACTOR=2.0
MOSAIC_INCLUDE_ZERO=1
MOSAIC_EPS_MODE=max
MOSAIC_JOBS=1
MOSAIC_KDU_THREADS=8
```

For one-off correction of existing TIFFs:

```bash
CH=ch04 Z_START=100 Z_END=100 \
MOSAIC_MODEL_NPZ=/path/to/model.npz \
./run_mosaic_correction_existing_tifs.sh /path/to/stitched_outputs A3
```

### 4. SWC Stitching

Enable:

```bash
ENABLE_SWC_STITCH=1
```

This calls `stitch_swc.py`, which:

- reads `PositionNNN_scaled.swc` files
- maps `Position001` to XML tile `0` by default
- applies the same BigStitcher transforms used by image stitching
- optionally rescales detector-local coordinates into full-resolution image coordinates
- writes one stitched SWC per Z slice

Outputs:

```text
<SWC_SLICE_DIR>/<GROUP>_<CH>_slice####.swc
```

Typical config:

```bash
SWC_INPUT_DIR=/absolute/path/to/swc_outputs/A3_ch04/scaled
SWC_OUT_DIR=/absolute/path/to/swc_outputs/A3_ch04/stitched
SWC_SLICE_DIR=${SWC_OUT_DIR}/slices
SWC_PATTERN=Position*_scaled.swc
SWC_POSITION_BASE=1
SWC_ORIGIN=all_tiles
SWC_PLACEMENT=integer
SWC_SCALE_X=9.0666666667
SWC_SCALE_Y=9.0666666667
SWC_SCALE_Z=2
SWC_SCALE_RADIUS=9.0666666667
SWC_Z_OFFSET=1
```

Use `inspect_swc.py` before stitching SWCs:

```bash
python3 inspect_swc.py --dir "$SWC_INPUT_DIR" --limit 5
```

Use `validate_swc_stitch.py` for a strict SWC transform check:

```bash
python3 validate_swc_stitch.py \
  --swc_dir "$SWC_INPUT_DIR" \
  --slice_dir "$SWC_SLICE_DIR" \
  --xml "$DATASET_XML"
```

### 5. Validation

Enable:

```bash
ENABLE_VALIDATE=1
EXPECTED_SLICES=271
```

The pipeline runs `check_pipeline_outputs.py` to check expected TIFF, JP2, mosaic-corrected, and SWC slice counts.

When a pipeline stage is enabled, validation marks that stage as required. For example, `ENABLE_IMAGE_STITCH=1` requires JP2 outputs, `KEEP_TIFF=1` also requires TIFF outputs, `MOSAIC_MODE=on` requires mosaic-corrected outputs, and `ENABLE_SWC_STITCH=1` requires SWC slice outputs.

Manual example:

```bash
python3 check_pipeline_outputs.py \
  --out_root "$OUT_ROOT" \
  --group A3 \
  --ch ch04 \
  --expected_slices 271 \
  --mosaic_root "$OUT_ROOT/mosaic_corrected" \
  --swc_slice_dir /path/to/swc_outputs/A3_ch04/stitched/slices
```

## Config Reference

Core:

```bash
GROUP=A3
CH=ch04
DATASET_XML=/absolute/path/to/dataset.xml
INPUT_ROOT=/absolute/path/to/raw_dataset_root
OUT_ROOT=/absolute/path/to/stitched_outputs
LOG_ROOT=/absolute/path/to/logs
Z_START=1
Z_END=271
```

Image stitching:

```bash
ENABLE_IMAGE_STITCH=1
INPUT_SUBDIR=round1
OUTPUT_LAYOUT=stitched_outputs
KEEP_TIFF=1
DIRECT_FROM_STACKS=1
JOBS=1
KDU_THREADS=8
WORK_ROOT=/tmp/_zslice_work
TMP_ROOT=/tmp/_zslice_tmp
```

Mosaic:

```bash
MOSAIC_MODE=off|assess|auto|on
MOSAIC_OUT_ROOT=${OUT_ROOT}/mosaic_corrected
MOSAIC_MODEL_NPZ=${MOSAIC_OUT_ROOT}/${GROUP}/${GROUP}_${CH}_model.npz
MOSAIC_QC_SLICES=1,50,100,150,200,271
MOSAIC_SIGMA_X=454
MOSAIC_SIGMA_Y=454
MOSAIC_MIN_FACTOR=0.5
MOSAIC_MAX_FACTOR=2.0
MOSAIC_INCLUDE_ZERO=1
```

SWC:

```bash
ENABLE_SWC_STITCH=0
SWC_INPUT_DIR=/absolute/path/to/scaled_swc
SWC_SLICE_DIR=/absolute/path/to/stitched/slices
SWC_SCALE_X=1
SWC_SCALE_Y=1
SWC_SCALE_Z=1
SWC_SCALE_RADIUS=1
```

## Key Utilities

- `run_pipeline.sh`: config-driven entrypoint for image stitching, optional mosaic correction, optional SWC/barcode stitching, and validation.
- `stitch_barcodes.py`: stitches per-tile decoded barcode Parquet files into exact mosaic coordinates, outputting companion per-slice SWC point clouds and spatial Parquet tables (see [BARCODE_OVERLAY_README.md](BARCODE_OVERLAY_README.md)).
- `bigstitcher_xml.py`: shared BigStitcher XML transform parser used by SWC stitching, barcode stitching, and validation.
- `correct_mosaic_tif.py`: applies a saved or computed row/column correction model to one stitched TIFF.
- `build_mosaic_correction_model.py`: builds a reusable correction model from selected stitched TIFF slices.
- `run_mosaic_correction_existing_tifs.sh`: applies mosaic correction to already generated stitched TIFFs.
- `check_pipeline_outputs.py`: validates expected output counts and required stages.
- `run_smoke_tests.sh`: small local sanity test for correction and validation wiring.

## Legacy Convenience Scripts

The `run_A2/`, `run_A3/`, and `run_A4/` scripts are retained for the original dataset and quick manual runs. For new datasets or publication use, prefer `run_pipeline.sh` with a config file.
