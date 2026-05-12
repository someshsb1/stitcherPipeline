    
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
_F_RE = re.compile(r"F(\d+)$")
_FOV_RE = re.compile(r"(?:^|[_-])F(\d{4})(?:[_-]|$)", re.IGNORECASE)

def folder_tile_num(folder):
    m = _F_RE.match(folder.name)
    if not m:
        raise ValueError("Folder '{}' not like F####".format(folder.name))
    return int(m.group(1))


def fov_from_name(name):
    m = _FOV_RE.search(name)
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


# ----------------------------
# Main
# ----------------------------
def main():
    ap = argparse.ArgumentParser(description="2D translation-only tile stitcher (BigStitcher XML).")
    ap.add_argument("--root", required=False, default="", help="Root containing F#### folders")
    ap.add_argument("--xml", required=True, help="dataset.xml from BigStitcher")
    ap.add_argument("--slice_tag", default="slice0100", help="Only files containing this tag are used")
    ap.add_argument("--out", required=True, help="Output stitched TIFF path")
    ap.add_argument("--tmp", default="", help="Memmap directory (local recommended)")
    ap.add_argument("--overlap", choices=["max", "overwrite"], default="max")  # IMPORTANT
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
    xml_path = Path(args.xml).absolute()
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
    logger.info("XML        : {}".format(xml_path))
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

    tile_channel_to_setup, setup_to_trans, xml_tiles, xml_channels = load_bigstitcher_maps(xml_path)
    logger.info("XML tiles range: [{}..{}], count={}".format(min(xml_tiles), max(xml_tiles), len(xml_tiles)))
    logger.info("XML channels: {}".format(sorted(xml_channels)))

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
        logger.info("Folder F range (present for slice): [{}..{}], unique={}".format(min(folder_nums), max(folder_nums), len(folder_nums)))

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

    logger.info("Allocating memmap canvas: {}".format(mm_path))
    canvas = np.memmap(str(mm_path), mode="w+", dtype=dtype, shape=shape)
    canvas[:] = 0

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

            if args.overlap == "overwrite":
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
            try:
                os.remove(str(mm_path))
            except Exception:
                pass
            return
    else:
        for idx, (p, tx, ty, H, W) in enumerate(placements, 1):
            img = tiff.imread(str(p))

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

            if args.overlap == "overwrite":
                canvas[y0:y1, x0:x1, ...] = img
            else:
                canvas[y0:y1, x0:x1, ...] = np.maximum(canvas[y0:y1, x0:x1, ...], img)

            if idx % args.progress_every == 0 or idx == len(placements):
                logger.info("Pasted {}/{}".format(idx, len(placements)))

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
