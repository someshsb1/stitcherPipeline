    
# stitcher.py
#!/usr/bin/env python3
# Python 3.5 compatible (no f-strings, no typing unions)

from __future__ import print_function
import argparse
import logging
import math
import os
import re
import signal
import subprocess
import sys
import time
import warnings
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import tifffile as tiff


# ----------------------------
# Flaky IO helpers (s3fs/FUSE)
# ----------------------------
warnings.filterwarnings("ignore", message=".*corrupted tag list.*")
warnings.filterwarnings("ignore", message=".*invalid page offset.*")

_MINIO_ALIAS = os.environ.get("MINIO_ALIAS", "").strip()
_MINIO_CACHE_DIR = os.environ.get("MINIO_CACHE_DIR", "").strip()


class _Timeout(Exception):
    pass


def _alarm_handler(signum, frame):
    raise _Timeout()


def with_timeout(seconds, fn, *a, **kw):
    """
    Linux-only timeout using SIGALRM / ITIMER_REAL.
    Works on EC2. Must run in main thread.
    """
    if seconds is None or seconds <= 0:
        return fn(*a, **kw)

    old = signal.signal(signal.SIGALRM, _alarm_handler)
    signal.setitimer(signal.ITIMER_REAL, float(seconds))
    try:
        return fn(*a, **kw)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, old)


def _warmup_read(path, nbytes=4096):
    try:
        f = open(path, "rb")
        try:
            f.read(nbytes)
        finally:
            f.close()
    except Exception:
        pass


def _is_minio_backend_dir(p):
    """
    Detect MinIO backend directory layout (xl.meta + part.*).
    """
    try:
        if not os.path.isdir(p):
            return False
        return os.path.exists(os.path.join(p, "xl.meta"))
    except Exception:
        return False


def _parse_minio_bucket_key(p):
    """
    Given a MinIO backend path like:
      .../minio/data/<bucket>/<key...>/<object>.tif
    return (bucket, key_with_slashes).
    """
    parts = os.path.abspath(p).split(os.sep)
    # find ".../minio/data/<bucket>/..."
    for i in range(0, len(parts) - 3):
        if parts[i] == "minio" and parts[i + 1] == "data":
            bucket = parts[i + 2]
            key = "/".join(parts[i + 3 :])
            if bucket and key:
                return bucket, key
    raise RuntimeError("Cannot parse minio backend path (expected .../minio/data/<bucket>/<key>): {}".format(p))


def _ensure_dir(p):
    try:
        os.makedirs(p)
    except Exception:
        if not os.path.isdir(p):
            raise


def _maybe_flock(lock_fh):
    try:
        import fcntl
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        return True
    except Exception:
        return False


def _mc_cp(alias, bucket, key, dest_path):
    src = "{}/{}/{}".format(alias, bucket, key)
    cmd = ["mc", "cp", "--quiet", src, dest_path]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = p.communicate()
    rc = p.returncode
    if rc != 0:
        msg = (err or out or b"").decode("utf-8", "replace").strip()
        raise RuntimeError("mc cp failed rc={} src={} dest={} err={}".format(rc, src, dest_path, msg))


def _resolve_stack_path_best_effort(p):
    """
    If p is a real file, return it.
    If p is a MinIO backend directory (xl.meta), download the object via `mc` into a cache dir and return that file.
    Otherwise return p unchanged.
    """
    try:
        if os.path.isfile(p):
            return p
    except Exception:
        pass

    if not _is_minio_backend_dir(p):
        return p

    if not _MINIO_ALIAS:
        raise RuntimeError(
            "Path looks like MinIO backend directory but MINIO_ALIAS is not set: {}".format(p)
        )

    bucket, key = _parse_minio_bucket_key(p)
    cache_root = _MINIO_CACHE_DIR
    if not cache_root:
        cache_root = os.path.join("/tmp", "_minio_tif_cache")
    dest_path = os.path.join(cache_root, bucket, *key.split("/"))
    _ensure_dir(os.path.dirname(dest_path))

    # if already cached, use it
    try:
        if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
            return dest_path
    except Exception:
        pass

    lock_path = dest_path + ".lock"
    _ensure_dir(os.path.dirname(lock_path))
    with open(lock_path, "w") as lock_fh:
        _maybe_flock(lock_fh)
        # check again after acquiring lock
        try:
            if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
                return dest_path
        except Exception:
            pass
        _mc_cp(_MINIO_ALIAS, bucket, key, dest_path)
        return dest_path


def read_page_u16_best_effort(tif_path, page0, retries=5, backoff_s=0.2, timeout_s=25.0):
    """
    Best-effort random access to a given page index in a TIFF stack.
    Returns (img_u16, None) on success or (None, errstr) on failure.
    """
    last_err = None

    def _read_once():
        local_path = _resolve_stack_path_best_effort(tif_path)
        _warmup_read(local_path, 4096)
        tf = None
        try:
            tf = tiff.TiffFile(local_path)
            pg = tf.pages[page0]
            img = pg.asarray()
            if img.ndim > 2:
                img = img.reshape((-1,) + img.shape[-2:]).max(axis=0)
            if img.dtype == np.uint16:
                return img
            return np.clip(img, 0, 65535).astype(np.uint16)
        finally:
            try:
                if tf is not None:
                    tf.close()
            except Exception:
                pass

    for attempt in range(1, retries + 1):
        try:
            img = with_timeout(timeout_s, _read_once)
            return img, None
        except _Timeout:
            last_err = "timeout>{}s".format(timeout_s)
        except Exception as e:
            last_err = repr(e)
        time.sleep(backoff_s * (1.0 + 0.6 * attempt))

    return None, "read_failed(p{}): {}".format(page0, last_err)


# ----------------------------
# XML helpers
# ----------------------------
def _local(tag):
    return tag.split("}", 1)[-1]

def find_first(elem, name):
    for e in elem.iter():
        if _local(e.tag) == name:
            return e
    return None

def find_all(elem, name):
    return [e for e in elem.iter() if _local(e.tag) == name]

def parse_affine_3x4(text):
    nums = [float(x) for x in (text or "").strip().split()]
    if len(nums) != 12:
        raise ValueError("Expected 12 numbers for 3x4 affine, got {}".format(len(nums)))
    m = np.array(nums, dtype=np.float64).reshape(3, 4)
    H = np.eye(4, dtype=np.float64)
    H[:3, :4] = m
    return H

def get_attr_from_viewsetup(vs, key):
    key = key.lower()
    for ch in list(vs):
        if _local(ch.tag).lower() in ("attributes", "attribute"):
            for g in list(ch):
                if _local(g.tag).lower() == key:
                    txt = (g.text or "").strip()
                    if txt == "":
                        return None
                    try:
                        return int(float(txt))
                    except Exception:
                        return txt
    return None

def load_bigstitcher_maps(xml_path):
    """
    Returns:
      tile_channel_to_setup[(tile:int, channel:int)] = setup_id(str)
      setup_to_trans[setup_id(str)][transform_name] = 4x4 matrix
      xml_tiles = set of tile ints
      xml_channels = set of channel ints
    """
    tree = ET.parse(str(xml_path))
    root = tree.getroot()

    seq = find_first(root, "SequenceDescription")
    vsps = find_first(seq, "ViewSetups") if seq is not None else None
    if vsps is None:
        raise RuntimeError("XML missing SequenceDescription/ViewSetups")

    tile_channel_to_setup = {}
    xml_tiles = set()
    xml_channels = set()

    for vs in find_all(vsps, "ViewSetup"):
        sid = find_first(vs, "id")
        if sid is None or not sid.text:
            continue
        setup_id = sid.text.strip()

        tile = get_attr_from_viewsetup(vs, "tile")
        channel = get_attr_from_viewsetup(vs, "channel")
        if tile is None or channel is None:
            continue

        tile = int(tile)
        channel = int(channel)
        tile_channel_to_setup[(tile, channel)] = setup_id
        xml_tiles.add(tile)
        xml_channels.add(channel)

    if not tile_channel_to_setup:
        raise RuntimeError("Failed to build (tile,channel)->setup mapping (no tiles found).")

    regs = find_first(root, "ViewRegistrations")
    if regs is None:
        raise RuntimeError("XML missing ViewRegistrations")
    
    setup_to_trans = {}
    for vr in find_all(regs, "ViewRegistration"):
        setup = (vr.attrib.get("setup") or "").strip()
        if not setup:
            s = find_first(vr, "setup") or find_first(vr, "setupAttribute")
            if s is not None and s.text:
                setup = s.text.strip()
        if not setup:
            continue

        trans = {}
        for vt in find_all(vr, "ViewTransform"):
            nm = find_first(vt, "Name")
            af = find_first(vt, "affine")
            if nm is None or af is None or (not nm.text) or (not af.text):
                continue
            name = nm.text.strip()
            trans[name] = parse_affine_3x4(af.text)

        if trans:
            setup_to_trans[setup] = trans

    if not setup_to_trans:
        raise RuntimeError("Failed to parse any transforms from ViewRegistrations.")

    return tile_channel_to_setup, setup_to_trans, xml_tiles, xml_channels


def load_csv_tile_maps(csv_path, tile_index_base=0):
    """
    Load tile translation maps directly from a CSV file (e.g. tile_config.csv or tile_manifest.csv).
    Returns:
      tile_channel_to_setup[(tile:int, channel:int)] = setup_id(str)
      setup_to_trans[setup_id(str)][transform_name] = 4x4 matrix
      xml_tiles = set of tile ints
      xml_channels = set of channel ints
    """
    import csv, io
    with open(str(csv_path), "rb") as f:
        raw = f.read()
    for marker in [b",fov_index", b"tile_id,tile_index", b"id,x,y", b"tile,x,y"]:
        idx = raw.find(marker)
        if idx != -1:
            raw = raw[idx:]
            break
    text = raw.decode("utf-8", "replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    tile_channel_to_setup = {}
    setup_to_trans = {}
    xml_tiles = set()
    xml_channels = {0}
    for i, r in enumerate(rows):
        if "fov_index" in r and r["fov_index"] != "":
            tile_num = int(r["fov_index"]) if tile_index_base == 0 else int(r["fov_index"]) + 1
        elif "id" in r and r["id"] != "":
            tile_num = (int(r["id"]) - 1) if tile_index_base == 0 else int(r["id"])
        elif "tile_index_1based" in r and r["tile_index_1based"] != "":
            tile_num = (int(r["tile_index_1based"]) - 1) if tile_index_base == 0 else int(r["tile_index_1based"])
        else:
            tile_num = i
        setup_id = str(i)
        if "x" in r and "y" in r:
            tx = float(r["x"])
            ty = float(r["y"])
            tz = float(r.get("z", 0.0))
        elif "origin_x_um" in r and "origin_y_um" in r:
            tx = float(r["origin_x_um"]) / 0.1102
            ty = float(r["origin_y_um"]) / 0.1102
            tz = float(r.get("origin_z_um", 0.0)) / 0.5
        else:
            continue
        affine = np.array([
            [1.0, 0.0, 0.0, tx],
            [0.0, 1.0, 0.0, ty],
            [0.0, 0.0, 1.0, tz],
            [0.0, 0.0, 0.0, 1.0]
        ], dtype=np.float64)
        tile_channel_to_setup[(tile_num, 0)] = setup_id
        setup_to_trans[setup_id] = {
            "Stitching Transform": affine,
            "Translation to Initial Grid": np.eye(4, dtype=np.float64)
        }
        xml_tiles.add(tile_num)
    return tile_channel_to_setup, setup_to_trans, xml_tiles, xml_channels


def get_translation(trans_map, logger=None):
    """
    Prefer initial grid translation when available, fallback to regular grid.
    Returns (ST, GRID) matrices (GRID may be identity).
    """
    ST = trans_map.get("Stitching Transform")
    if ST is None:
        return None, None

    GRID = trans_map.get("Translation to Initial Grid")
    if GRID is not None:
        return ST, GRID

    GRID = trans_map.get("Translation to Regular Grid")
    if GRID is not None and logger is not None:
        logger.warning("Using Translation to Regular Grid (Initial Grid missing).")
        return ST, GRID

    if logger is not None:
        logger.warning("No grid translation found; using zero offset.")
    return ST, np.eye(4, dtype=np.float64)


# ----------------------------
# File helpers
# ----------------------------
_F_RE = re.compile(r"(?:Position|F|[_-]P|[_-]F)?(\d+)$", re.IGNORECASE)
_FOV_RE = re.compile(r"(?:Position|F|[_-]P|[_-]F)(\d+)", re.IGNORECASE)

def folder_tile_num(folder):
    name = folder.name if hasattr(folder, "name") else str(folder)
    m = re.search(r"(?:Position|F)(\d+)", name, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)", name)
    if m:
        return int(m.group(1))
    raise ValueError("Folder '{}' contains no recognizable tile number (e.g. Position### or F####)".format(name))


def fov_from_name(name):
    name = str(name)
    m = re.search(r"(?:Position|F)(\d+)", name, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)", name)
    return int(m.group(1)) if m else None

def setup_logger(log_path, verbose):
    logger = logging.getLogger("stitch")
    logger.setLevel(logging.DEBUG)
    logger.handlers = []

    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(str(log_path))
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        logger.addHandler(fh)

    return logger

def gib(num_bytes):
    return num_bytes / (1024.0 ** 3)

def shift_bilinear(img, dx, dy):
    """
    Shift image right/down by (dx, dy) in [0,1) using bilinear interpolation.
    dx,dy are the fractional part ONLY.
    """
    if dx == 0.0 and dy == 0.0:
        return img

    if img.ndim == 2:
        pad = np.pad(img, ((1, 0), (1, 0)), mode="constant", constant_values=0)
    elif img.ndim == 3:
        pad = np.pad(img, ((1, 0), (1, 0), (0, 0)), mode="constant", constant_values=0)
    else:
        raise ValueError("Unsupported image ndim: {}".format(img.ndim))

    tx = 1.0 - dx
    ty = 1.0 - dy
    w00 = dx * dy
    w01 = tx * dy
    w10 = dx * ty
    w11 = tx * ty

    pad = pad.astype(np.float32, copy=False)
    if img.ndim == 2:
        out = (w00 * pad[:-1, :-1] +
               w01 * pad[:-1, 1:] +
               w10 * pad[1:, :-1] +
               w11 * pad[1:, 1:])
    else:
        out = (w00 * pad[:-1, :-1, :] +
               w01 * pad[:-1, 1:, :] +
               w10 * pad[1:, :-1, :] +
               w11 * pad[1:, 1:, :])

    if np.issubdtype(img.dtype, np.integer):
        info = np.iinfo(img.dtype)
        out = np.rint(out).clip(info.min, info.max).astype(img.dtype)
    else:
        out = out.astype(img.dtype, copy=False)
    return out


def make_feather_weight(H, W, feather_px=164, feather_x=None, feather_y=None, channels=None):
    """
    Generate a 2D distance-transform cosine feathering weight mask for tile overlap blending.
    Smoothly tapers to exactly 0.0 at outer borders, perfectly isotropic into corners.
    """
    fx = float(max(1, feather_x if feather_x is not None else feather_px))
    y_dist = np.minimum(np.arange(H), H - 1 - np.arange(H)).astype(np.float32)
    x_dist = np.minimum(np.arange(W), W - 1 - np.arange(W)).astype(np.float32)
    d2d = np.minimum(y_dist[:, None], x_dist[None, :])
    w2d = np.clip(d2d / fx, 0.0, 1.0)
    w2d = (0.5 - 0.5 * np.cos(np.pi * w2d)).astype(np.float32)
    if channels:
        return w2d[:, :, None]
    return w2d


def solve_tile_gains(placements, ff_profile=None, tile_crop=None, ds=8, logger=None):
    """
    Solve inter-tile intensity gains across all tissue overlaps using LSQR.
    """
    try:
        from scipy.sparse import lil_matrix
        from scipy.sparse.linalg import lsqr
    except ImportError:
        if logger:
            logger.warning("scipy.sparse not available; skipping inter-tile gain balancing.")
        return {p: 1.0 for p, *_ in placements}

    if logger:
        logger.info("Computing inter-tile gain balancing across {} tiles (ds={})...".format(len(placements), ds))

    cy0 = tile_crop[0] if tile_crop else 0
    cy1 = tile_crop[1] if tile_crop else None
    cx0 = tile_crop[2] if tile_crop else 0
    cx1 = tile_crop[3] if tile_crop else None

    ff_ds = ff_profile[::ds, ::ds] if ff_profile is not None else None

    downsampled_tiles = {}
    for p, tx, ty, H, W in placements:
        try:
            raw = tiff.imread(str(p))
            if tile_crop:
                raw = raw[cy0:cy1:ds, cx0:cx1:ds]
            else:
                raw = raw[::ds, ::ds]
            raw = raw.astype(np.float32)
            if ff_ds is not None:
                raw = raw / ff_ds[:raw.shape[0], :raw.shape[1]]
            downsampled_tiles[p] = raw
        except Exception as e:
            if logger:
                logger.warning("Could not read thumbnail for {}: {}".format(p, e))

    n_tiles = len(placements)
    overlap_pairs = []

    for i in range(n_tiles):
        p1, tx1, ty1, H1, W1 = placements[i]
        if p1 not in downsampled_tiles:
            continue
        for j in range(i + 1, n_tiles):
            p2, tx2, ty2, H2, W2 = placements[j]
            if p2 not in downsampled_tiles:
                continue

            ix_min = max(tx1, tx2)
            ix_max = min(tx1 + W1, tx2 + W2)
            iy_min = max(ty1, ty2)
            iy_max = min(ty1 + H1, ty2 + H2)

            if (ix_max - ix_min) > 40 and (iy_max - iy_min) > 40:
                y1_0 = int(round((iy_min - ty1) / ds))
                y1_1 = int(round((iy_max - ty1) / ds))
                x1_0 = int(round((ix_min - tx1) / ds))
                x1_1 = int(round((ix_max - tx1) / ds))

                y2_0 = int(round((iy_min - ty2) / ds))
                y2_1 = int(round((iy_max - ty2) / ds))
                x2_0 = int(round((ix_min - tx2) / ds))
                x2_1 = int(round((ix_max - tx2) / ds))

                s1 = downsampled_tiles[p1][y1_0:y1_1, x1_0:x1_1]
                s2 = downsampled_tiles[p2][y2_0:y2_1, x2_0:x2_1]
                mh = min(s1.shape[0], s2.shape[0])
                mw = min(s1.shape[1], s2.shape[1])
                if mh > 3 and mw > 3:
                    s1_sub = s1[:mh, :mw]
                    s2_sub = s2[:mh, :mw]
                    mask = (s1_sub > 60) & (s2_sub > 60)
                    if np.sum(mask) > 30:
                        med1 = np.median(s1_sub[mask])
                        med2 = np.median(s2_sub[mask])
                        if med1 > 30 and med2 > 30:
                            log_diff = float(np.log(med1) - np.log(med2))
                            weight = float(np.sqrt(np.sum(mask)))
                            overlap_pairs.append((i, j, log_diff, weight))

    if logger:
        logger.info("Found {} overlapping tile pairs with strong tissue signal.".format(len(overlap_pairs)))

    if overlap_pairs:
        A = lil_matrix((len(overlap_pairs) + 1, n_tiles), dtype=np.float32)
        b = np.zeros(len(overlap_pairs) + 1, dtype=np.float32)
        for row_idx, (i, j, log_diff, weight) in enumerate(overlap_pairs):
            A[row_idx, i] = weight
            A[row_idx, j] = -weight
            b[row_idx] = log_diff * weight
        A[-1, :] = 1.0 / n_tiles
        b[-1] = 0.0

        res = lsqr(A.tocsr(), b, damp=0.2)
        tile_gains = np.exp(-res[0])
        tile_gains /= np.median(tile_gains)
        tile_gains = np.clip(tile_gains, 0.40, 2.50)
        if logger:
            logger.info("Solved tile gains: min={:.3f}, max={:.3f}, std={:.3f}".format(
                tile_gains.min(), tile_gains.max(), tile_gains.std()
            ))
        return {placements[i][0]: float(tile_gains[i]) for i in range(n_tiles)}
    else:
        if logger:
            logger.info("No tissue overlap pairs found; using unity gains.")
        return {p: 1.0 for p, *_ in placements}


def apply_harmonic_degridding(canvas, pitch_x=2328.12, pitch_y=2330.35, workers=16, logger=None):
    """
    Apply 2D discrete delta harmonic notch filter across periodic tile lattice frequencies.
    Uses multi-threaded 2D rfft2/irfft2 to eliminate discrete Fourier grid spikes without blurring.
    """
    try:
        import scipy.fft as sfft
    except ImportError:
        if logger:
            logger.warning("scipy.fft not available; skipping harmonic de-gridding.")
        return

    H, W = canvas.shape[:2]
    dtype = canvas.dtype

    pad_H = sfft.next_fast_len(H)
    pad_W = sfft.next_fast_len(W)

    if logger:
        logger.info("Applying 2D discrete harmonic notch de-gridding on padded canvas ({}, {})...".format(pad_H, pad_W))

    pad_canvas = np.zeros((pad_H, pad_W), dtype=np.float32)
    pad_canvas[:H, :W] = canvas.astype(np.float32)

    F = sfft.rfft2(pad_canvas, workers=workers)
    del pad_canvas

    fy_step = pad_H / float(pitch_y)
    fx_step = pad_W / float(pitch_x)
    r_notch = 3.0

    n_notches = 0
    for m in range(0, 16):
        kx = m * fx_step
        ikx = int(round(kx))
        if ikx >= F.shape[1]:
            break
        for n in range(-16, 17):
            if m == 0 and n == 0:
                continue
            ky = (n * fy_step) % pad_H
            iky = int(round(ky))
            y_min = max(0, iky - 6)
            y_max = min(pad_H, iky + 7)
            x_min = max(0, ikx - 6)
            x_max = min(F.shape[1], ikx + 7)
            if y_max > y_min and x_max > x_min:
                yy = np.arange(y_min, y_max)
                xx = np.arange(x_min, x_max)
                dy = np.minimum(np.abs(yy - ky), pad_H - np.abs(yy - ky))
                dx = np.abs(xx - kx)
                dist2 = dy[:, None]**2 + dx[None, :]**2
                dip = 1.0 - 0.95 * np.exp(-dist2 / (2.0 * r_notch**2))
                F[y_min:y_max, x_min:x_max] *= dip
                n_notches += 1

    if logger:
        logger.info("Applied {} discrete 2D harmonic notches. Computing inverse 2D FFT...".format(n_notches))

    res = sfft.irfft2(F, s=(pad_H, pad_W), workers=workers)
    del F

    if np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        canvas[:] = np.rint(np.clip(res[:H, :W], info.min, info.max)).astype(dtype)
    else:
        canvas[:] = res[:H, :W].astype(dtype, copy=False)
    del res

    canvas.flush()
    if logger:
        logger.info("2D discrete harmonic notch de-gridding complete.")


# ----------------------------
# Main
# ----------------------------
def main():
    ap = argparse.ArgumentParser(description="2D translation-only tile stitcher (BigStitcher XML).")
    ap.add_argument("--root", required=False, default="", help="Root containing F#### folders")
    ap.add_argument("--xml", required=False, default="", help="dataset.xml from BigStitcher")
    ap.add_argument("--tile_config", "--coords_csv", default="", help="CSV with tile coords (tile_config.csv or tile_manifest.csv)")
    ap.add_argument("--slice_tag", default="slice0100", help="Only files containing this tag are used")
    ap.add_argument("--out", required=True, help="Output stitched TIFF path")
    ap.add_argument("--tmp", default="", help="Memmap directory (local recommended)")
    ap.add_argument("--overlap", choices=["max", "overwrite", "blend"], default="max")  # IMPORTANT
    ap.add_argument("--feather_px", type=int, default=200, help="Feather width for blend overlap in pixels (default: 200)")
    ap.add_argument("--feather_x", type=int, default=160, help="Horizontal feather width in pixels (default: 160)")
    ap.add_argument("--feather_y", type=int, default=280, help="Vertical feather width in pixels (default: 280)")
    ap.add_argument("--flatfield_profile", default="", help="Path to 2D flat-field profile (.npy) for optical vignetting correction")
    ap.add_argument("--balance_gains", type=int, default=1, help="1=balance inter-tile gains across tissue overlaps")
    ap.add_argument("--degrid", type=int, default=1, help="1=apply 2D discrete delta harmonic notch de-gridding filter (default: 1)")
    ap.add_argument("--pitch_x", type=float, default=2328.12, help="Horizontal tile pitch in pixels")
    ap.add_argument("--pitch_y", type=float, default=2330.35, help="Vertical tile pitch in pixels")
    ap.add_argument("--tile_crop", default="", help="Crop each input tile: y0,y1,x0,x1 (e.g. 56,2720,0,2492)")
    ap.add_argument("--bigtiff", action="store_true", help="Force BigTIFF output")
    ap.add_argument("--dry_run", action="store_true", help="Compute everything but do not read full pixels or write output")
    ap.add_argument("--log", default="", help="Log file path (optional)")
    ap.add_argument("--verbose", action="store_true", help="More console detail")
    ap.add_argument("--progress_every", type=int, default=25, help="Log progress every N tiles")

    ap.add_argument("--xml_channel", type=int, default=0, help="Which XML channel to use (0..3).")
    ap.add_argument("--force_offset", type=int, default=0, help="Force offset for xml_tile = F - offset (default: 0)")
    ap.add_argument("--use_subpixel", action="store_true", help="Apply subpixel bilinear shift for fractional translations")
    ap.add_argument("--stacks_list", default="", help="File with stack TIFF paths, one per line")
    ap.add_argument("--slice_index", type=int, default=0, help="1-based slice index when using --stacks_list")
    ap.add_argument("--page_timeout", type=float, default=25.0, help="seconds timeout per (open+seek+decode) attempt")
    ap.add_argument("--retries", type=int, default=5, help="retries per stack page read")
    ap.add_argument("--backoff", type=float, default=0.2, help="base sleep seconds between retries (exponential-ish)")
    ap.add_argument("--min_ok_frac", type=float, default=0.98, help="abort if ok_tiles < this fraction")
    ap.add_argument("--minio_alias", default="", help="`mc` alias for MinIO/S3 (only needed when stack paths are MinIO backend dirs)")
    ap.add_argument("--minio_cache_dir", default="", help="Local cache dir for downloaded TIFF objects (default: /tmp/_minio_tif_cache)")
    args = ap.parse_args()

    use_direct = bool(args.stacks_list)
    root_dir = Path(args.root).absolute() if args.root else None
    xml_path = Path(args.xml).absolute() if args.xml else None
    tile_config_path = Path(args.tile_config).absolute() if args.tile_config else None
    out_path = Path(args.out).absolute()
    tmp_dir = Path(args.tmp).absolute() if args.tmp else out_path.parent
    log_path = Path(args.log).absolute() if args.log else None

    logger = setup_logger(log_path, args.verbose)
    global _MINIO_ALIAS, _MINIO_CACHE_DIR
    if args.minio_alias:
        _MINIO_ALIAS = args.minio_alias.strip()
    if args.minio_cache_dir:
        _MINIO_CACHE_DIR = args.minio_cache_dir.strip()

    t0 = time.time()
    if use_direct:
        logger.info("Root       : (direct stacks mode)")
    else:
        logger.info("Root       : {}".format(root_dir))
    if xml_path:
        logger.info("XML        : {}".format(xml_path))
    if tile_config_path:
        logger.info("Tile config: {}".format(tile_config_path))
    logger.info("Slice tag  : {}".format(args.slice_tag))
    if use_direct:
        logger.info("Slice index: {}".format(args.slice_index))
    logger.info("Out        : {}".format(out_path))
    logger.info("Tmp        : {}".format(tmp_dir))
    logger.info("Overlap    : {}".format(args.overlap))
    logger.info("Dry run    : {}".format(args.dry_run))
    logger.info("XML channel: {}".format(args.xml_channel))
    logger.info("Offset     : {}".format(args.force_offset))
    logger.info("Subpixel   : {}".format(bool(args.use_subpixel)))
    tile_crop = None
    if args.tile_crop:
        try:
            cy0, cy1, cx0, cx1 = [int(v.strip()) for v in args.tile_crop.split(",")]
            tile_crop = (cy0, cy1, cx0, cx1)
            logger.info("Tile crop  : y=[{}..{}] x=[{}..{}]".format(cy0, cy1, cx0, cx1))
        except Exception:
            logger.error("Invalid --tile_crop format (expected y0,y1,x0,x1): {}".format(args.tile_crop))
            sys.exit(2)
    if log_path:
        logger.info("Log file   : {}".format(log_path))

    stack_paths = None
    if use_direct:
        if args.slice_index <= 0:
            logger.error("--slice_index is required and must be >= 1 when using --stacks_list")
            sys.exit(2)
        stacks_list_path = Path(args.stacks_list).absolute()
        if not stacks_list_path.exists():
            logger.error("Stacks list not found: {}".format(stacks_list_path))
            sys.exit(2)
        with open(str(stacks_list_path), "r") as f:
            stack_paths = [ln.strip() for ln in f if ln.strip()]
        if not stack_paths:
            logger.error("Stacks list is empty: {}".format(stacks_list_path))
            sys.exit(2)
        logger.info("Stacks list: {} (count={})".format(stacks_list_path, len(stack_paths)))
    else:
        if root_dir is None:
            logger.error("--root is required when not using --stacks_list")
            sys.exit(2)
        tif_paths = sorted(root_dir.rglob("*{}*.tif".format(args.slice_tag)))
        if not tif_paths:
            logger.error("No TIFFs found under {} matching '*{}*.tif'".format(root_dir, args.slice_tag))
            sys.exit(2)
        logger.info("Found tile TIFFs: {}".format(len(tif_paths)))

    if xml_path and xml_path.is_file():
        tile_channel_to_setup, setup_to_trans, xml_tiles, xml_channels = load_bigstitcher_maps(xml_path)
        logger.info("XML tiles range: [{}..{}], count={}".format(min(xml_tiles), max(xml_tiles), len(xml_tiles)))
        logger.info("XML channels: {}".format(sorted(xml_channels)))
    elif tile_config_path and tile_config_path.exists():
        tile_channel_to_setup, setup_to_trans, xml_tiles, xml_channels = load_csv_tile_maps(tile_config_path)
        logger.info("CSV tiles range: [{}..{}], count={}".format(min(xml_tiles), max(xml_tiles), len(xml_tiles)))
    else:
        logger.error("Either --xml or --tile_config must be provided and exist")
        sys.exit(2)

    offset = args.force_offset
    logger.info("Using forced offset: xml_tile = F - {}".format(offset))

    placements = []
    placement_map = {}
    min_x = min_y = 10 ** 18
    max_x = max_y = -10 ** 18
    dtype = None
    channels = None
    if use_direct:
        page0 = args.slice_index - 1
        folder_nums = []
        sample_img = None
        sample_path = None

        for p in stack_paths:
            img, _ = read_page_u16_best_effort(
                p, page0,
                retries=args.retries,
                backoff_s=args.backoff,
                timeout_s=args.page_timeout
            )
            if img is not None:
                sample_img = img
                sample_path = p
                break

        if sample_img is None:
            logger.error("Failed to read any stack page for slice {}. Aborting.".format(args.slice_index))
            sys.exit(4)

        tile_H, tile_W = sample_img.shape[0], sample_img.shape[1]
        dtype = sample_img.dtype
        if sample_img.ndim == 3 and sample_img.shape[2] in (3, 4):
            channels = sample_img.shape[2]
        if tile_crop:
            cy0, cy1, cx0, cx1 = tile_crop
            tile_H = cy1 - cy0
            tile_W = cx1 - cx0
        logger.info("Sample stack: {} | page_shape={} dtype={}".format(sample_path, sample_img.shape, dtype))

        for p in stack_paths:
            fname = os.path.basename(p)
            Fnum = fov_from_name(fname)
            if Fnum is None:
                logger.warning("Skipping stack with no F#### in name: {}".format(fname))
                continue
            folder_nums.append(Fnum)

            xml_tile = Fnum - offset
            setup_id = tile_channel_to_setup.get((xml_tile, args.xml_channel))
            if setup_id is None:
                continue

            trans_map = setup_to_trans.get(setup_id, {})
            ST, GRID = get_translation(trans_map, logger=logger)
            if ST is None:
                logger.error("Setup {} missing required Stitching Transform for xml_tile={} (F{:04d})".format(setup_id, xml_tile, Fnum))
                sys.exit(4)

            tr = ST[:3, 3] + GRID[:3, 3]
            tx = float(tr[0])
            ty = float(tr[1])
            if tile_crop:
                tx += cx0
                ty += cy0

            placements.append((p, tx, ty, tile_H, tile_W))
            placement_map[p] = (tx, ty, tile_H, tile_W)

            min_x = min(min_x, int(math.floor(tx)))
            min_y = min(min_y, int(math.floor(ty)))
            max_x = max(max_x, int(math.ceil(tx + tile_W)))
            max_y = max(max_y, int(math.ceil(ty + tile_H)))

        if folder_nums:
            logger.info("F range (from stack names): [{}..{}], unique={}".format(min(folder_nums), max(folder_nums), len(set(folder_nums))))
        unmapped_F = [f for f in set(folder_nums) if (f - offset) not in xml_tiles]
        if unmapped_F:
            logger.warning("Unmapped stack tiles under offset {}: {} (first 30) {}".format(offset, len(unmapped_F), sorted(unmapped_F)[:30]))
    else:
        folder_nums = sorted(set([folder_tile_num(p.parent) for p in tif_paths]))
        logger.info("Folder tile range (present for slice): [{}..{}], unique={}".format(min(folder_nums), max(folder_nums), len(folder_nums)))

        if offset == 0 and min(folder_nums) == 1 and (0 in xml_tiles) and (max(folder_nums) not in xml_tiles):
            offset = 1
            logger.info("Auto-detected 1-based tile IDs with 0-based coordinate map: adjusted offset=1")

        unmapped_F = [f for f in folder_nums if (f - offset) not in xml_tiles]
        if unmapped_F:
            logger.warning("Unmapped folder tiles under offset {}: {} (first 30) {}".format(offset, len(unmapped_F), unmapped_F[:30]))

        sample_F = folder_nums[:3] + folder_nums[-3:]
        logger.info("Sample F tiles: {}".format(sample_F))

        for idx, p in enumerate(tif_paths, 1):
            Fnum = folder_tile_num(p.parent)
            xml_tile = Fnum - offset

            setup_id = tile_channel_to_setup.get((xml_tile, args.xml_channel))
            if setup_id is None:
                continue

            trans_map = setup_to_trans.get(setup_id, {})
            ST, GRID = get_translation(trans_map, logger=logger)
            if ST is None:
                logger.error("Setup {} missing required Stitching Transform for xml_tile={} (F{:04d})".format(setup_id, xml_tile, Fnum))
                sys.exit(4)

            tr = ST[:3, 3] + GRID[:3, 3]
            tx = float(tr[0])
            ty = float(tr[1])

            with tiff.TiffFile(str(p)) as tf:
                page = tf.pages[0]
                shp = page.shape
                dt = page.dtype

            if dtype is None:
                dtype = dt
                if len(shp) == 3 and shp[2] in (3, 4):
                    channels = shp[2]
                logger.info("Sample tile: {} | shape={} dtype={}".format(p, shp, dt))

            H, W = shp[0], shp[1]
            if tile_crop:
                cy0, cy1, cx0, cx1 = tile_crop
                H = cy1 - cy0
                W = cx1 - cx0
                tx += cx0
                ty += cy0

            placements.append((p, tx, ty, H, W))
            placement_map[p] = (tx, ty, H, W)

            if Fnum in sample_F:
                logger.info("F{:04d} -> xml_tile {} -> setup {} -> (tx,ty)=({},{})".format(Fnum, xml_tile, setup_id, tx, ty))

            min_x = min(min_x, int(math.floor(tx)))
            min_y = min(min_y, int(math.floor(ty)))
            max_x = max(max_x, int(math.ceil(tx + W)))
            max_y = max(max_y, int(math.ceil(ty + H)))

            if args.verbose and (idx % args.progress_every == 0):
                logger.debug("Scanned {}/{} files...".format(idx, len(tif_paths)))

    if not placements:
        logger.error("No placements matched XML mapping. Offset/channel mismatch.")
        sys.exit(10)

    out_W = int(max_x - min_x)
    out_H = int(max_y - min_y)
    ch = channels or 1
    bytes_per = np.dtype(dtype).itemsize * ch
    est_bytes = out_W * out_H * bytes_per

    logger.info("Canvas extents: x=[{}..{}] y=[{}..{}]".format(min_x, max_x, min_y, max_y))
    logger.info("Estimated canvas: {} x {} x {}, dtype={} => {:.2f} GiB".format(out_H, out_W, ch, dtype, gib(est_bytes)))
    logger.info("Tiles placed: {} (matched XML)".format(len(placements)))

    if args.dry_run:
        logger.info("Dry run enabled: stopping before allocating canvas / reading full pixels / writing output.")
        logger.info("Elapsed: {:.1f}s".format(time.time() - t0))
        return

    tmp_dir.mkdir(parents=True, exist_ok=True)
    mm_path = tmp_dir / (out_path.stem + ".memmap")
    shape = (out_H, out_W, ch) if channels else (out_H, out_W)

    ff_profile = None
    if getattr(args, "flatfield_profile", None) and os.path.isfile(args.flatfield_profile):
        logger.info("Loading flat-field profile: {}".format(args.flatfield_profile))
        try:
            import scipy.ndimage as ndi
            ff_raw = np.load(args.flatfield_profile)
            tile_h_ref, tile_w_ref = placements[0][3], placements[0][4]
            if ff_raw.shape != (tile_h_ref, tile_w_ref):
                logger.info("Rescaling flat-field profile from {} to ({}, {})...".format(ff_raw.shape, tile_h_ref, tile_w_ref))
                ff_profile = ndi.zoom(ff_raw, (float(tile_h_ref) / ff_raw.shape[0], float(tile_w_ref) / ff_raw.shape[1]), order=1).astype(np.float32)
            else:
                ff_profile = ff_raw.astype(np.float32)
            ff_profile = np.clip(ff_profile, 0.4, 2.0)
            logger.info("Flat-field profile ready (min={:.3f}, max={:.3f}, shape={})".format(
                float(ff_profile.min()), float(ff_profile.max()), ff_profile.shape
            ))
        except Exception as e:
            logger.error("Failed to load flat-field profile: {}".format(repr(e)))
            sys.exit(5)

    logger.info("Allocating memmap canvas: {}".format(mm_path))
    canvas = np.memmap(str(mm_path), mode="w+", dtype=dtype, shape=shape)
    canvas[:] = 0

    do_blend = (args.overlap == "blend")
    if do_blend:
        acc_path = tmp_dir / (out_path.stem + "_acc.memmap")
        w_path = tmp_dir / (out_path.stem + "_w.memmap")
        logger.info("Allocating blend accumulator memmaps: {} and {}".format(acc_path, w_path))
        canvas_acc = np.memmap(str(acc_path), mode="w+", dtype=np.float32, shape=shape)
        canvas_w = np.memmap(str(w_path), mode="w+", dtype=np.float32, shape=shape)
        canvas_acc[:] = 0.0
        canvas_w[:] = 0.0
        cached_w = {}

    gain_map = {}
    if do_blend and args.balance_gains and not use_direct and not args.dry_run:
        gain_map = solve_tile_gains(placements, ff_profile=ff_profile, tile_crop=tile_crop, ds=8, logger=logger)

    logger.info("Pasting tiles...")
    if use_direct:
        page0 = args.slice_index - 1
        total_stacks = len(stack_paths)
        ok = 0
        miss = 0
        placed = 0

        for idx, p in enumerate(stack_paths, 1):
            if p == sample_path and sample_img is not None:
                img, err = sample_img, None
            else:
                img, err = read_page_u16_best_effort(
                    p, page0,
                    retries=args.retries,
                    backoff_s=args.backoff,
                    timeout_s=args.page_timeout
                )
            if img is None:
                miss += 1
                logger.warning("MISS slice={} ({})".format(args.slice_index, err))
                continue

            ok += 1
            placement = placement_map.get(p)
            if placement is None:
                continue

            tx, ty, H, W = placement
            if tile_crop:
                cy0, cy1, cx0, cx1 = tile_crop
                img = img[cy0:cy1, cx0:cx1]
            if ff_profile is not None:
                img_flat = img.astype(np.float32) / ff_profile
                if not do_blend:
                    if np.issubdtype(dtype, np.integer):
                        info = np.iinfo(dtype)
                        img = np.rint(np.clip(img_flat, info.min, info.max)).astype(dtype)
                    else:
                        img = img_flat.astype(dtype)
                else:
                    img = img_flat
            H, W = img.shape[0], img.shape[1]

            x0_f = tx - min_x
            y0_f = ty - min_y
            x0 = int(math.floor(x0_f))
            y0 = int(math.floor(y0_f))

            if args.use_subpixel:
                fx = x0_f - x0
                fy = y0_f - y0
                if fx < 0.0: fx = 0.0
                if fy < 0.0: fy = 0.0
                if fx > 0.999999: fx = 0.999999
                if fy > 0.999999: fy = 0.999999
                if fx != 0.0 or fy != 0.0:
                    img = shift_bilinear(img, fx, fy)

            x1 = x0 + W
            y1 = y0 + H
            if x1 > canvas.shape[1] or y1 > canvas.shape[0]:
                logger.warning("Tile out of bounds for {}: ({}, {}) exceeds canvas {}".format(p, x1, y1, canvas.shape))
                continue

            if do_blend:
                w_tile = cached_w.get((H, W))
                if w_tile is None:
                    w_tile = make_feather_weight(H, W, args.feather_px, channels=channels)
                    cached_w[(H, W)] = w_tile
                w_eff = w_tile * (img > 0)
                canvas_acc[y0:y1, x0:x1, ...] += img.astype(np.float32, copy=False) * w_eff
                canvas_w[y0:y1, x0:x1, ...] += w_eff
            elif args.overlap == "overwrite":
                canvas[y0:y1, x0:x1, ...] = img
            else:
                canvas[y0:y1, x0:x1, ...] = np.maximum(canvas[y0:y1, x0:x1, ...], img)

            placed += 1
            if idx % args.progress_every == 0 or idx == total_stacks:
                logger.info("Pasted {}/{} (ok={} miss={})".format(placed, len(placements), ok, miss))

        min_ok = int(max(10, args.min_ok_frac * total_stacks))
        if ok < min_ok:
            logger.error("Too many missing tiles (ok {} / {}). Aborting.".format(ok, total_stacks))
            try:
                del canvas
            except Exception:
                pass
            if do_blend:
                try:
                    del canvas_acc, canvas_w
                    os.remove(str(acc_path))
                    os.remove(str(w_path))
                except Exception:
                    pass
            try:
                os.remove(str(mm_path))
            except Exception:
                pass
            return
    else:
        for idx, (p, tx, ty, H, W) in enumerate(placements, 1):
            img = tiff.imread(str(p))
            if tile_crop:
                cy0, cy1, cx0, cx1 = tile_crop
                img = img[cy0:cy1, cx0:cx1]
            gain = gain_map.get(p, 1.0)
            if ff_profile is not None:
                img_flat = (img.astype(np.float32) / ff_profile) * gain
                if not do_blend:
                    if np.issubdtype(dtype, np.integer):
                        info = np.iinfo(dtype)
                        img = np.rint(np.clip(img_flat, info.min, info.max)).astype(dtype)
                    else:
                        img = img_flat.astype(dtype)
                else:
                    img = img_flat
            elif gain != 1.0:
                img = (img.astype(np.float32) * gain).astype(dtype)
            H, W = img.shape[0], img.shape[1]

            x0_f = tx - min_x
            y0_f = ty - min_y
            x0 = int(math.floor(x0_f))
            y0 = int(math.floor(y0_f))

            # Optional subpixel correction (off by default; your “working” script did integer placement)
            if args.use_subpixel:
                fx = x0_f - x0
                fy = y0_f - y0
                if fx < 0.0: fx = 0.0
                if fy < 0.0: fy = 0.0
                if fx > 0.999999: fx = 0.999999
                if fy > 0.999999: fy = 0.999999
                if fx != 0.0 or fy != 0.0:
                    img = shift_bilinear(img, fx, fy)

            x1 = x0 + W
            y1 = y0 + H

            if do_blend:
                w_tile = cached_w.get((H, W))
                if w_tile is None:
                    w_tile = make_feather_weight(H, W, feather_px=args.feather_px, feather_x=args.feather_x, feather_y=args.feather_y, channels=channels)
                    cached_w[(H, W)] = w_tile
                w_eff = w_tile * (img > 0)
                canvas_acc[y0:y1, x0:x1, ...] += img.astype(np.float32, copy=False) * w_eff
                canvas_w[y0:y1, x0:x1, ...] += w_eff
            elif args.overlap == "overwrite":
                canvas[y0:y1, x0:x1, ...] = img
            else:
                canvas[y0:y1, x0:x1, ...] = np.maximum(canvas[y0:y1, x0:x1, ...], img)

            if idx % args.progress_every == 0 or idx == len(placements):
                logger.info("Pasted {}/{}".format(idx, len(placements)))

    if do_blend:
        logger.info("Normalizing blended canvas...")
        chunk_rows = 1024
        for r0 in range(0, out_H, chunk_rows):
            r1 = min(out_H, r0 + chunk_rows)
            acc_blk = canvas_acc[r0:r1]
            w_blk = canvas_w[r0:r1]
            valid = w_blk > 0
            norm_blk = np.zeros_like(acc_blk)
            norm_blk[valid] = acc_blk[valid] / w_blk[valid]
            if np.issubdtype(dtype, np.integer):
                info = np.iinfo(dtype)
                canvas[r0:r1] = np.rint(np.clip(norm_blk, info.min, info.max)).astype(dtype)
            else:
                canvas[r0:r1] = norm_blk.astype(dtype, copy=False)
        canvas.flush()
        del canvas_acc, canvas_w
        try:
            os.remove(str(acc_path))
            os.remove(str(w_path))
        except Exception:
            pass

        if args.degrid:
            apply_harmonic_degridding(canvas, pitch_x=args.pitch_x, pitch_y=args.pitch_y, workers=16, logger=logger)
    else:
        canvas.flush()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    use_bigtiff = args.bigtiff or (gib(est_bytes) > 3.5)
    logger.info("Writing TIFF (bigtiff={}) -> {}".format(use_bigtiff, out_path))
    tiff.imwrite(str(out_path), canvas, bigtiff=use_bigtiff)

    logger.info("DONE. Output: {}".format(out_path))
    logger.info("Memmap file: {} (delete if you want)".format(mm_path))
    logger.info("Elapsed: {:.1f}s".format(time.time() - t0))

if __name__ == "__main__":
    main()
