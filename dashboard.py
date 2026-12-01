#!/usr/bin/env python3
"""
Enhanced BigStitcher Pipeline Dashboard.

Monitors every step of the stitching pipeline:
1. Active Pipeline Phase (Image Stitching -> Mosaic Correction -> Barcode Stitching -> Validation)
2. Live Active Worker Ticker (Tile extraction count, memmap, tile placement, Kakadu compression)
3. Full Per-Slice Progression Matrix (Raw TIFF/JP2, Mosaic TIFF/JP2, Barcode SWC/Parquet)
4. System Resource Telemetry (CPU, RAM, NVMe scratch, NFS storage)
5. Live Console Log Streaming (pipeline stdout/stderr tail)
"""

from __future__ import print_function
import argparse
import glob
import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

HTTPServerClass = ThreadedHTTPServer

LOG_RE = re.compile(r"zslice_([^_]+)_slice(\d{4})_(\d+_\d+)\.log$")
PASTED_RE = re.compile(r"Pasted\s+(\d+)\/(\d+)")
PASTED_DETAIL_RE = re.compile(r"Pasted\s+(\d+)\/(\d+)\s+\(ok=(\d+)\s+miss=(\d+)\)")
EXTRACT_RE = re.compile(r"EXTRACT_DONE.*ok_tiles=(\d+)\s+missing_tiles=(\d+)\s+total_stacks=(\d+)")


def _tail_lines(path, max_lines=200):
    """Tail last max_lines from a file efficiently."""
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = 8192
            data = b""
            while size > 0 and data.count(b"\n") <= max_lines:
                step = block if size >= block else size
                size -= step
                f.seek(size, os.SEEK_SET)
                data = f.read(step) + data
            lines = data.splitlines()[-max_lines:]
            return [ln.decode("utf-8", "replace") for ln in lines]
    except Exception:
        return []


def _read_proc_meminfo():
    info = {}
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
    except Exception:
        pass
    return info


def _read_proc_stat_cpu():
    try:
        with open("/proc/stat", "r") as f:
            line = f.readline()
        parts = line.split()
        if parts and parts[0] == "cpu":
            return [int(x) for x in parts[1:]]
    except Exception:
        pass
    return None


def _cpu_percent(last, current):
    if not last or not current:
        return None
    delta = [c - l for c, l in zip(current, last)]
    total = float(sum(delta))
    idle = float(delta[3] + (delta[4] if len(delta) > 4 else 0))
    if total <= 0:
        return None
    return 100.0 * (total - idle) / total


def _disk_usage(path):
    if not path or not os.path.exists(path):
        return None
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - free
        return {"path": path, "total": total, "used": used, "free": free}
    except Exception:
        return None


def _format_bytes(num):
    if num is None:
        return "n/a"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0:
            return "{:.1f} {}".format(num, unit)
        num /= 1024.0
    return "{:.1f} PB".format(num)


def load_env_config(path):
    """Parse pipeline environment configuration file (.env)."""
    config = {}
    if not os.path.isfile(path):
        return config
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                key = key.strip().replace("export ", "")
                val = val.strip().strip('"').strip("'")
                val = re.sub(r"\$\{[^:]+:-([^}]+)\}", r"\1", val)
                val = val.replace("${HOME}", os.path.expanduser("~")).replace("$HOME", os.path.expanduser("~"))
                for k, v in list(config.items()):
                    val = val.replace("${" + k + "}", str(v)).replace("$" + k, str(v))
                config[key] = val
    return config


def detect_running_pipeline():
    """Detect running run_pipeline.sh and zslice_worker.py processes via /proc."""
    info = {
        "pipeline_running": False,
        "pipeline_pid": None,
        "active_slice": None,
        "active_slices": [],
        "slice_pids": {},
        "slice_pid": None,
        "stage_desc": None,
        "cmdline": "",
    }
    try:
        for pid_str in os.listdir("/proc"):
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            cmdline_path = os.path.join("/proc", pid_str, "cmdline")
            try:
                with open(cmdline_path, "rb") as f:
                    cmdline = f.read().replace(b"\x00", b" ").decode("utf-8", "ignore")
            except Exception:
                continue

            if "run_pipeline.sh" in cmdline and "grep" not in cmdline:
                info["pipeline_running"] = True
                info["pipeline_pid"] = pid
                info["cmdline"] = cmdline

            if "zslice_worker.py" in cmdline:
                m = re.search(r"--slice\s+(\d+)", cmdline)
                if m:
                    s_num = int(m.group(1))
                    info["active_slices"].append(s_num)
                    info["slice_pids"][s_num] = pid
                    if info["active_slice"] is None:
                        info["active_slice"] = s_num
                        info["slice_pid"] = pid
            elif "correct_mosaic_tif.py" in cmdline or "run_mosaic_correction" in cmdline:
                info["stage_desc"] = "Mosaic Intensity Correction"
            elif "stitch_barcodes.py" in cmdline or "stitch_swc.py" in cmdline:
                info["stage_desc"] = "Barcode Point Cloud Stitching"
    except Exception:
        pass
    info["active_slices"].sort()
    return info


def get_latest_pipeline_log(log_root, group, wl):
    """Find the latest pipeline orchestrator log file."""
    search_dirs = [
        os.path.join(log_root, "_logs", "pipeline", group, wl),
        os.path.join(log_root, "_logs", "pipeline", group),
        os.path.join(log_root, "_logs", "pipeline"),
    ]
    candidates = []
    for d in search_dirs:
        if os.path.isdir(d):
            candidates.extend(glob.glob(os.path.join(d, "pipeline_*.log")))
    if not candidates:
        if os.path.isfile("stitching_mouse_1k.log"):
            return "stitching_mouse_1k.log"
        return ""
    candidates.sort(key=os.path.getmtime, reverse=True)
    return candidates[0]


def parse_pipeline_phase(pipeline_log_path, active_info):
    """Determine the current high-level stage from the pipeline log and processes."""
    if not active_info["pipeline_running"]:
        if pipeline_log_path:
            lines = _tail_lines(pipeline_log_path, max_lines=40)
            text = "\n".join(lines)
            if "PIPELINE DONE" in text:
                return "Completed (All Stages Done)"
            if "ERROR" in text or "FAILED" in text:
                return "Failed / Stopped with Error"
        return "Idle / Not Running"

    if active_info["stage_desc"]:
        return active_info["stage_desc"]

    if pipeline_log_path:
        lines = _tail_lines(pipeline_log_path, max_lines=60)
        for ln in reversed(lines):
            if "===== validation =====" in ln:
                return "Stage 4: Output Validation"
            if "===== SWC stitching =====" in ln:
                return "Stage 3: Barcode / SWC Point Stitching"
            if "===== mosaic correction =====" in ln:
                return "Stage 2: Mosaic Intensity Correction"
            if "===== image stitching =====" in ln:
                return "Stage 1: Image Stitching (Z-Slice Worker)"

    if active_info["active_slices"]:
        return "Stage 1: Image Stitching (Slices {})".format(", ".join(str(x) for x in active_info["active_slices"]))
    if active_info["active_slice"] is not None:
        return "Stage 1: Image Stitching (Slice {})".format(active_info["active_slice"])

    return "Pipeline Initializing"


class PipelineDashboard:
    def __init__(self, config_dict, config_path=None):
        self.config_path = config_path
        self.cfg_mtime = os.path.getmtime(config_path) if config_path and os.path.isfile(config_path) else 0
        self._init_config(config_dict)

    def _init_config(self, config_dict):
        self.cfg = config_dict
        self.group = config_dict.get("GROUP", "mouse_1k")
        self.wl = config_dict.get("CH", config_dict.get("WL", "FP"))
        raw_out = config_dict.get("OUT_ROOT", "/mnt/nfs/main/M38/main/stitched_outputs/mouse_1k")
        self.out_root = raw_out
        self.log_root = config_dict.get("LOG_ROOT", os.path.expanduser("~/somesh/stitching_job_working"))
        self.work_root = config_dict.get("WORK_ROOT", "/tmp/_zslice_work")

        # Handle mosaic_corrected out_root
        if "mosaic_corrected" in raw_out:
            self.mosaic_out_root = raw_out
            parent = os.path.dirname(raw_out.rstrip("/"))
            self.raw_out_root = parent if parent else raw_out
        else:
            self.raw_out_root = raw_out
            self.mosaic_out_root = config_dict.get("MOSAIC_OUT_ROOT", os.path.join(raw_out, "mosaic_corrected"))

        # Barcode SWC and Parquet directories
        swc_dir = config_dict.get("SWC_SLICE_DIR")
        if not swc_dir or not os.path.isdir(swc_dir):
            cand = os.path.join(self.raw_out_root, "swc_stitched", "slices")
            if os.path.isdir(cand):
                swc_dir = cand
            else:
                swc_dir = os.path.join(self.out_root, "swc_stitched", "slices")
        self.swc_slice_dir = swc_dir

        pq_dir = config_dict.get("BARCODE_PARQUET_DIR")
        if not pq_dir or not os.path.isdir(pq_dir):
            cand = os.path.join(self.raw_out_root, "spatial_parquet", "slices")
            if os.path.isdir(cand):
                pq_dir = cand
            else:
                pq_dir = os.path.join(self.out_root, "spatial_parquet", "slices")
        self.parquet_slice_dir = pq_dir

        self.z_start = int(config_dict.get("Z_START", 1))
        self.z_end = int(config_dict.get("Z_END", config_dict.get("EXPECTED_SLICES", 201)))

    def check_reload_config(self):
        if self.config_path and os.path.isfile(self.config_path):
            try:
                mtime = os.path.getmtime(self.config_path)
                if mtime > self.cfg_mtime:
                    self.cfg_mtime = mtime
                    new_cfg = load_env_config(self.config_path)
                    for k in ["OUT_ROOT", "LOG_ROOT", "GROUP", "CH", "WL", "WORK_ROOT", "MOSAIC_OUT_ROOT"]:
                        if k in os.environ:
                            new_cfg[k] = os.environ[k]
                    self._init_config(new_cfg)
            except Exception:
                pass

    def collect_file_sets(self):
        """Pre-scan output directories in single calls for microsecond lookups."""
        dirs = {
            "raw_jp2": os.path.join(self.raw_out_root, self.group, "JP2"),
            "raw_tif": os.path.join(self.raw_out_root, self.group, "TIFF"),
            "mos_jp2": os.path.join(self.mosaic_out_root, self.group, "JP2"),
            "mos_tif": os.path.join(self.mosaic_out_root, self.group, "TIFF"),
            "mos_jpg": os.path.join(self.mosaic_out_root, self.group, "JPG"),
            "swc": self.swc_slice_dir,
            "parquet": self.parquet_slice_dir,
        }
        file_maps = {}
        for key, d in dirs.items():
            file_maps[key] = {}
            if os.path.isdir(d):
                try:
                    for ent in os.scandir(d):
                        if ent.is_file():
                            file_maps[key][ent.name] = {
                                "size": ent.stat().st_size,
                                "mtime": ent.stat().st_mtime,
                                "path": ent.path,
                            }
                except Exception:
                    pass
        return file_maps

    def collect_slice_logs(self):
        """Map slice numbers to their latest zslice log file."""
        log_dir = os.path.join(self.log_root, "_logs", self.group, self.wl)
        latest_logs = {}
        if not os.path.isdir(log_dir):
            return latest_logs
        try:
            for ent in os.scandir(log_dir):
                if not ent.is_file():
                    continue
                m = LOG_RE.match(ent.name)
                if not m:
                    continue
                s_id = int(m.group(2))
                mtime = ent.stat().st_mtime
                if s_id not in latest_logs or mtime > latest_logs[s_id]["mtime"]:
                    latest_logs[s_id] = {
                        "path": ent.path,
                        "mtime": mtime,
                        "name": ent.name,
                    }
        except Exception:
            pass
        return latest_logs

    def get_active_work_status(self, slice_num):
        """Check tile extraction progress in /tmp/_zslice_work for a running slice."""
        sub_dir = os.path.join(self.work_root, "{}_slice{:04d}".format(self.group, slice_num), self.wl)
        if not os.path.isdir(sub_dir):
            sub_dir = os.path.join(self.work_root, "{}_slice{:04d}".format(self.group, slice_num))
        if not os.path.isdir(sub_dir):
            sub_dir = os.path.join(self.work_root, "slice{:04d}".format(slice_num), self.wl)
        if os.path.isdir(sub_dir):
            try:
                entries = os.listdir(sub_dir)
                return len(entries)
            except Exception:
                pass
        return None

    def get_status_payload(self, cpu_last):
        self.check_reload_config()
        active_info = detect_running_pipeline()
        pipeline_log = get_latest_pipeline_log(self.log_root, self.group, self.wl)
        phase_desc = parse_pipeline_phase(pipeline_log, active_info)

        file_maps = self.collect_file_sets()
        slice_logs = self.collect_slice_logs()

        items = []
        raw_jp2_done_count = 0
        mosaic_done_count = 0
        swc_done_count = 0
        parquet_done_count = 0

        for s in range(self.z_start, self.z_end + 1):
            tag = "slice{:04d}".format(s)
            fn_raw_jp2 = "{}_{}_{}_stitched.jp2".format(self.group, self.wl, tag)
            fn_raw_tif = "{}_{}_{}_stitched.tif".format(self.group, self.wl, tag)

            # In mosaic_out_root, check both standard name and suffixed name
            fn_mos_suf_jp2 = "{}_{}_{}_stitched_mosaic_corrected.jp2".format(self.group, self.wl, tag)
            fn_mos_suf_tif = "{}_{}_{}_stitched_mosaic_corrected.tif".format(self.group, self.wl, tag)

            raw_jp2_meta = file_maps["raw_jp2"].get(fn_raw_jp2)
            raw_tif_meta = file_maps["raw_tif"].get(fn_raw_tif)

            mos_jp2_meta = file_maps["mos_jp2"].get(fn_raw_jp2) or file_maps["mos_jp2"].get(fn_mos_suf_jp2)
            mos_tif_meta = file_maps["mos_tif"].get(fn_raw_tif) or file_maps["mos_tif"].get(fn_mos_suf_tif)

            fn_mos_jpg = "{}_{}_{}_stitched.jpg".format(self.group, self.wl, tag)
            mos_jpg_meta = file_maps["mos_jpg"].get(fn_mos_jpg)

            fn_swc = "{}_{}_{}.swc".format(self.group, self.wl, tag)
            fn_pq = "{}_{}_{}.parquet".format(self.group, self.wl, tag)
            swc_meta = file_maps["swc"].get(fn_swc)
            pq_meta = file_maps["parquet"].get(fn_pq)

            has_raw_jp2 = raw_jp2_meta is not None
            has_raw_tif = raw_tif_meta is not None
            has_mos_jp2 = mos_jp2_meta is not None
            has_mos_tif = mos_tif_meta is not None
            has_swc = swc_meta is not None
            has_pq = pq_meta is not None

            if has_raw_jp2:
                raw_jp2_done_count += 1
            if has_mos_jp2:
                mosaic_done_count += 1
            if has_swc:
                swc_done_count += 1
            if has_pq:
                parquet_done_count += 1

            is_active = (s in active_info.get("active_slices", []))

            # Determine detailed current step and status
            status = "pending"
            step = "Pending"
            last_line = ""
            mtime = 0

            log_info = slice_logs.get(s)
            lines = []
            if log_info:
                mtime = log_info["mtime"]
                lines = _tail_lines(log_info["path"], max_lines=40)
                if lines:
                    last_line = lines[-1]

            if is_active:
                status = "running"
                stitcher_log = log_info["path"].replace(".log", "_stitcher.log") if log_info else ""
                st_lines = _tail_lines(stitcher_log, max_lines=30) if (stitcher_log and os.path.isfile(stitcher_log)) else []
                st_text = "\n".join(st_lines)
                lines_text = "\n".join(lines[-15:]) if lines else ""

                extracted_count = self.get_active_work_status(s)
                if extracted_count is not None and extracted_count < 321 and not st_lines:
                    step = "Extracting Tiles ({}/321)".format(extracted_count)
                elif st_lines:
                    for sln in reversed(st_lines):
                        if "Writing TIFF" in sln or "Writing BigTIFF" in sln:
                            step = "Writing BigTIFF Mosaic"
                            break
                        elif "harmonic notch" in sln.lower() or "inverse 2d fft" in sln.lower():
                            step = "Harmonic Notch De-Gridding (2D FFT)"
                            break
                        elif "normalizing blended" in sln.lower():
                            step = "Normalizing Blended Canvas"
                            break
                        m_p = PASTED_RE.search(sln)
                        if m_p:
                            step = "Stitching & Blending ({}/{})".format(m_p.group(1), m_p.group(2))
                            break
                        elif "gain balancing" in sln.lower() or "solved tile gains" in sln.lower():
                            step = "LSQR Gain Equalization"
                            break
                        elif "allocating" in sln.lower():
                            step = "Allocating Canvas Memmap"
                            break
                    if "stitchTIF_JP2.sh" in lines_text or "kdu_compress" in lines_text:
                        step = "Compressing JP2 (Kakadu)"
                elif "stitchTIF_JP2.sh" in lines_text or "kdu_compress" in lines_text:
                    step = "Compressing JP2 (Kakadu)"
                elif "Writing BigTIFF" in lines_text or "Writing TIFF" in lines_text:
                    step = "Writing BigTIFF Mosaic"
                else:
                    step = "Extracting Tiles ({}/321)".format(extracted_count) if (extracted_count and extracted_count < 321) else "Worker Running"

            elif has_mos_jp2:
                if has_swc:
                    status = "complete"
                    step = "Complete (Mosaic + Barcode)"
                else:
                    status = "mosaic_done"
                    step = "Mosaic Done"
            elif has_raw_jp2 and "mosaic_corrected" not in self.out_root:
                status = "image_done"
                step = "Raw Image Complete"
            elif log_info:
                text_tail = "\n".join(lines[-20:]) if lines else ""
                if "ERROR" in text_tail or "Aborting" in text_tail:
                    status = "error"
                    step = "Error during execution"
                else:
                    status = "pending"
                    step = "Pending Mosaic Correction"
            else:
                status = "pending"
                step = "Pending"

            items.append({
                "slice": s,
                "status": status,
                "step": step,
                "is_active": is_active,
                "raw_jp2": raw_jp2_meta,
                "raw_tif": raw_tif_meta,
                "mos_jp2": mos_jp2_meta,
                "mos_tif": mos_tif_meta,
                "mos_jpg": mos_jpg_meta,
                "swc": swc_meta,
                "parquet": pq_meta,
                "last_line": last_line,
                "mtime": mtime,
            })

        # Telemetry
        now = time.time()
        cpu_now = _read_proc_stat_cpu()
        cpu_pct = _cpu_percent(cpu_last, cpu_now)
        meminfo = _read_proc_meminfo()

        # Pipeline log tail
        pipe_tail = _tail_lines(pipeline_log, max_lines=40)

        # Active worker summary
        active_step_desc = "None"
        active_slices = active_info.get("active_slices", [])
        if active_slices:
            descriptions = []
            for act_s in active_slices:
                for itm in items:
                    if itm["slice"] == act_s:
                        descriptions.append("Slice {:04d}: {}".format(act_s, itm["step"]))
                        break
            active_step_desc = " &bull; ".join(descriptions)

        total_slices = (self.z_end - self.z_start + 1)
        return {
            "now": now,
            "group": self.group,
            "wl": self.wl,
            "phase": phase_desc,
            "active_info": active_info,
            "active_step_desc": active_step_desc,
            "slices_total": total_slices,
            "counts": {
                "raw_image": raw_jp2_done_count,
                "mosaic": mosaic_done_count,
                "jpg": len(file_maps.get("mos_jpg", {})),
                "swc": swc_done_count,
                "parquet": parquet_done_count,
            },
            "cpu_pct": cpu_pct,
            "mem_kib": meminfo,
            "disk": [
                _disk_usage("/"),
                _disk_usage(self.work_root),
                _disk_usage(self.out_root),
            ],
            "pipeline_log_path": pipeline_log,
            "pipeline_tail": pipe_tail,
            "items": items,
        }, cpu_now


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, obj):
        try:
            data = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            pass

    def _send_html(self, html):
        try:
            data = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            pass

    def do_GET(self):
        if self.path.startswith("/api/status"):
            payload, cpu_now = self.server.dashboard.get_status_payload(self.server.cpu_last)
            self.server.cpu_last = cpu_now
            self._send_json(payload)
            return

        if self.path.startswith("/api/log"):
            log_path = ""
            if "file=" in self.path:
                try:
                    from urllib.parse import parse_qs, urlparse
                    qs = parse_qs(urlparse(self.path).query)
                    log_path = qs.get("file", [""])[0]
                except Exception:
                    pass
            lines = _tail_lines(log_path, max_lines=150)
            self._send_json({"file": log_path, "lines": lines})
            return

        if self.path.startswith("/thumb/"):
            m = re.search(r"/thumb/(\d+)", self.path)
            if m:
                s_num = int(m.group(1))
                tag = "slice{:04d}".format(s_num)
                fn = "{}_{}_{}_stitched.jpg".format(self.server.dashboard.group, self.server.dashboard.wl, tag)
                p = os.path.join(self.server.dashboard.mosaic_out_root, self.server.dashboard.group, "JPG", fn)
                if os.path.isfile(p):
                    try:
                        with open(p, "rb") as f:
                            content = f.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(content)))
                        self.send_header("Cache-Control", "public, max-age=86400")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(content)
                        return
                    except Exception:
                        return
            self.send_error(404, "Thumbnail not found")
            return

        self._send_html(BUILD_DASHBOARD_HTML(self.server.dashboard.group, self.server.dashboard.wl))


def BUILD_DASHBOARD_HTML(group, wl):
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Mosaic Corrected Stitching Monitor - {group} / {wl}</title>
  <style>
    :root {{
      --bg: #0d1117;
      --card-bg: #161b22;
      --border: #30363d;
      --text: #c9d1d9;
      --text-muted: #8b949e;
      --accent: #58a6ff;
      --green: #3fb950;
      --yellow: #d29922;
      --purple: #bc8cff;
      --red: #f85149;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-size: 13px;
    }}
    header {{
      background: #010409;
      border-bottom: 1px solid var(--border);
      padding: 12px 24px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }}
    header h1 {{ margin: 0; font-size: 16px; font-weight: 600; display: flex; align-items: center; gap: 8px; }}
    .badge-pill {{
      display: inline-block; padding: 2px 8px; border-radius: 12px; font-size: 11px; font-weight: 600;
    }}
    .pulse {{
      width: 8px; height: 8px; border-radius: 50%; background: var(--green); display: inline-block;
      box-shadow: 0 0 0 0 rgba(63, 185, 80, 0.7); animation: pulse-green 2s infinite;
    }}
    @keyframes pulse-green {{
      0% {{ transform: scale(0.95); box-shadow: 0 0 0 0 rgba(63, 185, 80, 0.7); }}
      70% {{ transform: scale(1); box-shadow: 0 0 0 6px rgba(63, 185, 80, 0); }}
      100% {{ transform: scale(0.95); box-shadow: 0 0 0 0 rgba(63, 185, 80, 0); }}
    }}
    .container {{ padding: 20px 24px; max-width: 1700px; margin: 0 auto; }}
    .grid-4 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; margin-bottom: 20px; }}
    .card {{
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px;
    }}
    .card-title {{ font-size: 12px; font-weight: 600; color: var(--text-muted); text-transform: uppercase; margin-bottom: 8px; }}
    .card-value {{ font-size: 20px; font-weight: 700; color: #fff; margin-bottom: 4px; }}
    .card-sub {{ font-size: 12px; color: var(--text-muted); }}

    /* Progress bars */
    .prog-container {{ margin-top: 10px; }}
    .prog-bar-bg {{ background: #21262d; border-radius: 4px; height: 8px; overflow: hidden; margin-top: 4px; }}
    .prog-bar-fill {{ background: var(--green); height: 100%; border-radius: 4px; transition: width 0.4s ease; }}
    .prog-bar-accent {{ background: var(--accent); }}

    /* Controls bar */
    .controls {{
      display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; flex-wrap: wrap; gap: 12px;
    }}
    .filter-group {{ display: flex; gap: 8px; }}
    .btn {{
      background: #21262d; border: 1px solid var(--border); color: var(--text); padding: 5px 12px;
      border-radius: 6px; cursor: pointer; font-size: 12px; font-weight: 500;
    }}
    .btn:hover {{ background: #30363d; }}
    .btn.active {{ background: #1f6feb; border-color: #388bfd; color: #fff; }}
    .search-input {{
      background: #0d1117; border: 1px solid var(--border); color: #fff; padding: 6px 12px;
      border-radius: 6px; font-size: 12px; width: 240px;
    }}

    /* Table */
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th, td {{ padding: 8px 12px; border-bottom: 1px solid #21262d; text-align: left; }}
    th {{ background: #161b22; color: var(--text-muted); font-weight: 600; }}
    tr:hover {{ background: rgba(255, 255, 255, 0.02); }}
    .status-badge {{
      display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; text-transform: uppercase;
    }}
    .st-running {{ background: rgba(56, 139, 253, 0.2); color: #58a6ff; border: 1px solid rgba(56, 139, 253, 0.4); }}
    .st-complete {{ background: rgba(63, 185, 80, 0.2); color: #3fb950; border: 1px solid rgba(63, 185, 80, 0.4); }}
    .st-mosaic_done {{ background: rgba(63, 185, 80, 0.2); color: #3fb950; border: 1px solid rgba(63, 185, 80, 0.4); }}
    .st-image_done {{ background: rgba(210, 153, 34, 0.2); color: #d29922; border: 1px solid rgba(210, 153, 34, 0.4); }}
    .st-pending {{ background: rgba(139, 148, 158, 0.1); color: #8b949e; border: 1px solid rgba(139, 148, 158, 0.3); }}
    .st-error {{ background: rgba(248, 81, 73, 0.2); color: #f85149; border: 1px solid rgba(248, 81, 73, 0.4); }}

    .out-ok {{ color: var(--green); font-weight: 500; }}
    .out-muted {{ color: var(--text-muted); }}
    .out-na {{ color: #484f58; }}
    .truncate {{ max-width: 340px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-family: monospace; font-size: 11px; }}

    /* Console Drawer */
    .console-drawer {{
      margin-top: 24px; background: #010409; border: 1px solid var(--border); border-radius: 8px; overflow: hidden;
    }}
    .console-header {{
      background: #161b22; padding: 10px 16px; font-weight: 600; font-size: 12px;
      display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--border);
    }}
    .console-body {{
      padding: 12px 16px; font-family: monospace; font-size: 11px; color: #8b949e;
      height: 220px; overflow-y: auto; white-space: pre-wrap; line-height: 1.4;
    }}
  </style>
</head>
<body>
  <header>
    <h1>
      <span class="pulse"></span>
      Google Antigravity &bull; Stitching Operations Dashboard
      <span class="badge-pill" style="background:#238636; color:#fff;">{group} / {wl} &bull; Mosaic Corrected</span>
    </h1>
    <div style="font-size: 12px; color: var(--text-muted);" id="header-right">
      Auto-refresh: <b>Active (4s)</b> &bull; Updated: <span id="last-refresh">--</span>
    </div>
  </header>

  <div class="container">
    <!-- Top Metrics Grid -->
    <div class="grid-4">
      <div class="card">
        <div class="card-title">Active Pipeline Stage</div>
        <div class="card-value" id="card-phase" style="font-size: 17px; color: var(--accent);">Loading...</div>
        <div class="card-sub" id="card-process-info">Checking process status...</div>
      </div>

      <div class="card">
        <div class="card-title">Mosaic Corrected Completion</div>
        <div class="card-value" id="card-slice-counts">-- / 201</div>
        <div class="prog-container">
          <div style="display:flex; justify-content:space-between; font-size:11px; color:var(--text-muted);">
            <span>Mosaic Corrected (JP2 + TIFF)</span>
            <span id="prog-pct-mos">0%</span>
          </div>
          <div class="prog-bar-bg"><div class="prog-bar-fill" id="bar-mos" style="width: 0%;"></div></div>
          <div style="display:flex; justify-content:space-between; font-size:10px; color:var(--text-muted); margin-top:6px;">
            <span>JPG Thumbs: <b id="sub-jpg-cnt" style="color:var(--accent);">--</b></span>
            <span>Raw Images: <b id="sub-raw-cnt">--</b></span>
            <span>SWC Barcodes: <b id="sub-swc-cnt">--</b></span>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">Current Step in Action</div>
        <div class="card-value" id="card-active-step" style="font-size: 15px; color: #fff;">Idle</div>
        <div class="card-sub truncate" id="card-active-log">--</div>
      </div>

      <div class="card">
        <div class="card-title">System Telemetry</div>
        <div class="card-value" id="card-cpu" style="font-size: 16px;">CPU: --%</div>
        <div class="card-sub" id="card-mem">RAM: --</div>
        <div class="card-sub" id="card-disk" style="margin-top:2px;">Disk: --</div>
      </div>
    </div>

    <!-- Controls -->
    <div class="controls">
      <div class="filter-group">
        <button class="btn active" onclick="setFilter('all', this)">All Slices (<span id="cnt-all">0</span>)</button>
        <button class="btn" onclick="setFilter('running', this)">Active (<span id="cnt-running">0</span>)</button>
        <button class="btn" onclick="setFilter('complete', this)">Mosaic Done (<span id="cnt-complete">0</span>)</button>
        <button class="btn" onclick="setFilter('pending', this)">Pending (<span id="cnt-pending">0</span>)</button>
      </div>
      <div>
        <input type="text" id="slice-search" class="search-input" placeholder="Jump to slice (e.g. 50)..." oninput="applyFilter()">
      </div>
    </div>

    <!-- Main Table -->
    <div class="card" style="padding: 0; overflow: hidden;">
      <table>
        <thead>
          <tr>
            <th style="width: 60px;">Slice</th>
            <th style="width: 120px;">Status</th>
            <th>Current Pipeline Step</th>
            <th style="width: 270px;">Mosaic Corrected (TIFF / JP2 / JPG)</th>
            <th>Raw Image (TIFF / JP2)</th>
            <th>Barcode Overlay (SWC / Parquet)</th>
            <th>Last Update</th>
            <th>Log Excerpt</th>
          </tr>
        </thead>
        <tbody id="table-body">
          <tr><td colspan="8" style="text-align:center; padding: 24px; color:var(--text-muted);">Loading live pipeline status...</td></tr>
        </tbody>
      </table>
    </div>

    <!-- Live Console Drawer -->
    <div class="console-drawer">
      <div class="console-header">
        <span>Live Pipeline Orchestrator Console (<span id="log-filename">pipeline.log</span>)</span>
        <button class="btn" onclick="scrollConsoleBottom()" style="padding: 2px 8px; font-size: 11px;">Scroll Bottom</button>
      </div>
      <div class="console-body" id="console-body">Connecting to log stream...</div>
    </div>
  </div>

  <script>
    var currentFilter = 'all';
    var allItems = [];

    function fmtBytes(n) {{
      if (!n) return '--';
      var u = ['B','KB','MB','GB','TB'];
      var i = 0;
      while (n >= 1024 && i < u.length - 1) {{ n /= 1024; i++; }}
      return n.toFixed(1) + ' ' + u[i];
    }}

    function setFilter(filter, btn) {{
      currentFilter = filter;
      document.querySelectorAll('.filter-group .btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      applyFilter();
    }}

    function applyFilter() {{
      var search = document.getElementById('slice-search').value.trim();
      var tbody = document.getElementById('table-body');
      tbody.innerHTML = '';

      var filtered = allItems.filter(item => {{
        if (search && !('' + item.slice).includes(search)) return false;
        if (currentFilter === 'all') return true;
        if (currentFilter === 'running') return item.is_active || item.status === 'running';
        if (currentFilter === 'complete') return item.status === 'complete' || item.status === 'mosaic_done' || item.mos_jp2;
        if (currentFilter === 'pending') return item.status === 'pending' && !item.is_active && !item.mos_jp2;
        return true;
      }});

      if (filtered.length === 0) {{
        tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; padding: 20px; color:var(--text-muted);">No slices match the selected filter.</td></tr>';
        return;
      }}

      filtered.forEach(item => {{
        var tr = document.createElement('tr');
        var stCls = 'st-' + item.status;
        var stText = item.is_active ? 'RUNNING' : (item.mos_jp2 ? 'MOSAIC DONE' : item.status.toUpperCase());
        if (item.status === 'complete' || item.status === 'mosaic_done' || item.mos_jp2) {{
          stCls = 'st-complete';
        }}

        var mosTiff = item.mos_tif ? fmtBytes(item.mos_tif.size) : '--';
        var mosJp2 = item.mos_jp2 ? fmtBytes(item.mos_jp2.size) : '--';
        var mosJpg = item.mos_jpg ? fmtBytes(item.mos_jpg.size) : '--';
        var mosCell = (item.mos_tif || item.mos_jp2)
          ? `<span class="out-ok">TIFF: ${{mosTiff}}</span> &bull; <span class="out-ok">JP2: ${{mosJp2}}</span>` +
            (item.mos_jpg ? ` &bull; <a href="/thumb/${{item.slice}}" target="_blank" style="color:var(--accent); font-weight:600; text-decoration:none;" title="Open Thumbnail Image">JPG: ${{mosJpg}}</a>` : '')
          : `<span class="out-na">Pending</span>`;

        var rawTiff = item.raw_tif ? fmtBytes(item.raw_tif.size) : '--';
        var rawJp2 = item.raw_jp2 ? fmtBytes(item.raw_jp2.size) : '--';
        var rawCell = (item.raw_tif || item.raw_jp2)
          ? `<span class="out-muted">TIFF: ${{rawTiff}}</span> &bull; <span class="out-muted">JP2: ${{rawJp2}}</span>`
          : `<span class="out-na">Not generated</span>`;

        var swcSize = item.swc ? fmtBytes(item.swc.size) : '--';
        var pqSize = item.parquet ? fmtBytes(item.parquet.size) : '--';
        var bcCell = (item.swc || item.parquet)
          ? `<span class="out-ok">SWC: ${{swcSize}}</span> &bull; <span class="out-ok">PQ: ${{pqSize}}</span>`
          : `<span class="out-na">Not generated</span>`;

        var updateStr = item.mtime ? new Date(item.mtime * 1000).toLocaleTimeString() : '--';

        tr.innerHTML = `
          <td><b>#${{String(item.slice).padStart(4, '0')}}</b></td>
          <td><span class="status-badge ${{stCls}}">${{stText}}</span></td>
          <td style="color:${{item.is_active ? 'var(--accent)' : 'inherit'}};">${{item.step}}</td>
          <td>${{mosCell}}</td>
          <td>${{rawCell}}</td>
          <td>${{bcCell}}</td>
          <td>${{updateStr}}</td>
          <td class="truncate" title="${{item.last_line || ''}}">${{item.last_line || '--'}}</td>
        `;
        tbody.appendChild(tr);
      }});
    }}

    function scrollConsoleBottom() {{
      var c = document.getElementById('console-body');
      c.scrollTop = c.scrollHeight;
    }}

    function refresh() {{
      fetch('/api/status')
        .then(r => r.json())
        .then(data => {{
          document.getElementById('last-refresh').textContent = new Date().toLocaleTimeString();

          // Phase & Process info
          document.getElementById('card-phase').textContent = data.phase || 'Idle';
          var pInfo = data.active_info;
          var pTxt = pInfo.pipeline_running
            ? `Pipeline Running (PID ${{pInfo.pipeline_pid}})`
            : 'Pipeline process stopped';
          document.getElementById('card-process-info').textContent = pTxt;

          // Counts & progress
          var mosCount = data.counts.mosaic;
          var rawCount = data.counts.raw_image;
          var swcCount = data.counts.swc;
          var total = data.slices_total || 201;
          var pctMos = Math.round((mosCount / total) * 100);

          document.getElementById('card-slice-counts').textContent = `${{mosCount}} / ${{total}} Slices`;
          document.getElementById('prog-pct-mos').textContent = pctMos + '%';
          document.getElementById('bar-mos').style.width = pctMos + '%';
          document.getElementById('sub-jpg-cnt').textContent = `${{data.counts.jpg || 0}} / ${{total}}`;
          document.getElementById('sub-raw-cnt').textContent = `${{rawCount}} / ${{total}}`;
          document.getElementById('sub-swc-cnt').textContent = `${{swcCount}} / ${{total}}`;

          // Active step
          document.getElementById('card-active-step').textContent = data.active_step_desc;
          if (data.active_info.active_slices && data.active_info.active_slices.length > 0) {{
            document.getElementById('card-active-step').style.color = 'var(--accent)';
          }} else {{
            document.getElementById('card-active-step').style.color = '#fff';
          }}

          // System telemetry
          var cpu = data.cpu_pct !== null ? data.cpu_pct.toFixed(1) + '%' : '--%';
          document.getElementById('card-cpu').textContent = 'CPU: ' + cpu;

          var mem = data.mem_kib || {{}};
          if (mem.MemTotal && mem.MemAvailable) {{
            var usedMem = (mem.MemTotal - mem.MemAvailable) * 1024;
            var totMem = mem.MemTotal * 1024;
            document.getElementById('card-mem').textContent = `RAM: ${{fmtBytes(usedMem)}} / ${{fmtBytes(totMem)}}`;
          }}

          var d1 = (data.disk && data.disk[1]) ? data.disk[1] : null;
          if (d1) {{
            document.getElementById('card-disk').textContent = `Work Scratch: ${{fmtBytes(d1.used)}} / ${{fmtBytes(d1.total)}}`;
          }}

          // Update slice items
          allItems = data.items || [];
          var cRunning = 0, cComplete = 0, cPending = 0;
          allItems.forEach(i => {{
            if (i.is_active || i.status === 'running') cRunning++;
            else if (i.status === 'complete' || i.status === 'mosaic_done' || i.mos_jp2) cComplete++;
            else cPending++;
          }});
          document.getElementById('cnt-all').textContent = allItems.length;
          document.getElementById('cnt-running').textContent = cRunning;
          document.getElementById('cnt-complete').textContent = cComplete;
          document.getElementById('cnt-pending').textContent = cPending;

          applyFilter();

          // Console
          if (data.pipeline_log_path) {{
            document.getElementById('log-filename').textContent = data.pipeline_log_path.split('/').pop();
          }}
          if (data.pipeline_tail && data.pipeline_tail.length) {{
            var cBody = document.getElementById('console-body');
            var isAtBottom = (cBody.scrollHeight - cBody.clientHeight <= cBody.scrollTop + 50);
            cBody.textContent = data.pipeline_tail.join('\\n');
            if (isAtBottom) scrollConsoleBottom();
          }}
        }})
        .catch(err => {{
          console.error('Refresh error:', err);
        }});
    }}

    refresh();
    setInterval(refresh, 4000);
  </script>
</body>
</html>
""".format(group=group, wl=wl)


def main():
    ap = argparse.ArgumentParser(description="Enhanced BigStitcher Pipeline Dashboard")
    ap.add_argument("config_file", nargs="?", default="", help="Optional path to pipeline config .env")
    ap.add_argument("--port", type=int, default=8080, help="HTTP dashboard port (default: 8080)")
    args = ap.parse_args()

    # Determine config file
    config_file = args.config_file
    if not config_file:
        env_files = sorted(glob.glob("configs/*.env"))
        if "configs/mouse_1k_barcode_fp.env" in env_files:
            config_file = "configs/mouse_1k_barcode_fp.env"
        elif env_files:
            config_file = env_files[0]

    cfg = {}
    if config_file and os.path.isfile(config_file):
        print("Loading dashboard config from: {}".format(config_file))
        cfg = load_env_config(config_file)
    else:
        print("Notice: No config file found, using defaults and active processes.")

    # Override from environment variables if present
    for k in ["OUT_ROOT", "LOG_ROOT", "GROUP", "CH", "WL", "WORK_ROOT", "MOSAIC_OUT_ROOT"]:
        if k in os.environ:
            cfg[k] = os.environ[k]

    port = int(os.environ.get("DASHBOARD_PORT", args.port))
    dashboard = PipelineDashboard(cfg, config_path=config_file)

    HTTPServerClass.allow_reuse_address = True
    server = HTTPServerClass(("0.0.0.0", port), DashboardHandler)
    server.dashboard = dashboard
    server.cpu_last = _read_proc_stat_cpu()

    print("\n" + "=" * 60)
    print("  STITCHING PIPELINE DASHBOARD ACTIVE")
    print("  URL        : http://0.0.0.0:{}".format(port))
    print("  Group / Ch : {} / {}".format(dashboard.group, dashboard.wl))
    print("  Outputs    : {}".format(dashboard.out_root))
    print("  Log Root   : {}".format(dashboard.log_root))
    print("=" * 60 + "\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")


if __name__ == "__main__":
    main()
