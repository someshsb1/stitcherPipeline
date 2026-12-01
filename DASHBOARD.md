# Stitching Pipeline Real-Time Dashboard

`dashboard.py` is a comprehensive real-time web monitor for the BigStitcher pipeline. It provides end-to-end visibility into every stage of the execution:

1. **High-Level Pipeline Phase**: Tracks orchestrator stages (`Image Stitching` $\rightarrow$ `Mosaic Intensity Correction` $\rightarrow$ `Barcode Point Stitching` $\rightarrow$ `Validation`).
2. **Live Active Step Ticker**: Shows the exact sub-step running right now (e.g. `Extracting Tiles (193/321)` $\rightarrow$ `Pasting & Cosine Blending` $\rightarrow$ `BigTIFF Writing` $\rightarrow$ `Kakadu JP2 Compression`).
3. **Multi-Stage Output Matrix**: Per-slice status showing presence and file sizes for:
   - Raw Stitched TIFF & JP2
   - Mosaic Corrected TIFF & JP2
   - Barcode SWC Point Clouds & Spatial Parquets
4. **System Resource Telemetry**: Live CPU utilization %, available vs total RAM, NVMe scratch disk usage, and NFS storage space.
5. **Integrated Live Console**: Streams the latest log output from `pipeline_*.log` and active slice workers directly in the browser.

---

## Quick Start

### 1. Launch the Dashboard
You can run `dashboard.py` directly with zero setup; it automatically auto-detects `configs/mouse_1k_barcode_fp.env` (or you can pass any `.env` file explicitly):

```bash
# Auto-detects configuration and starts on port 8080:
python3 dashboard.py

# Or pass a specific config file / port:
python3 dashboard.py configs/mouse_1k_barcode_fp.env --port 8080
```

### 2. View in Browser
- **Locally**: Open [http://localhost:8080](http://localhost:8080)
- **Remotely (via SSH port forwarding)**:
  Run on your local machine:
  ```bash
  ssh -L 8080:127.0.0.1:8080 someshbalani@<remote-host>
  ```
  Then open `http://localhost:8080` in your local browser.

---

## Dashboard Features

- **Executive Cards**:
  - **Active Pipeline Stage**: Shows the current pipeline phase, running process PID, and elapsed runtime.
  - **Slices Completion**: High-level progress counter and visual completion bar (e.g. `2 / 201 slices`).
  - **Current Step in Action**: Real-time ticker for active tile extraction, pasting, or compression.
  - **System Telemetry**: Multi-core CPU %, RAM consumption, and disk capacity.
- **Slice Grid Controls**:
  - Filter pills: `All Slices`, `Active`, `Completed`, `Pending`.
  - Search box: Instantly filter or jump to any specific slice (e.g. `100`).
- **Live Console Drawer**:
  - Live auto-scrolling log tail directly from the pipeline orchestrator.
