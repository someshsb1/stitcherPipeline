#!/usr/bin/env python3
# zslice_worker.py
# Python 3.5+ compatible
from __future__ import print_function

import os
import sys
import time
import re
import argparse
import subprocess
import shutil
import signal
import warnings
import glob

try:
    # Py3
    from urllib.parse import urlparse
except Exception:
    urlparse = None

import numpy as np
import tifffile as t


# -------------------------
# Noise suppression (tifffile prints these on some mounts)
# -------------------------
warnings.filterwarnings("ignore", message=".*corrupted tag list.*")
warnings.filterwarnings("ignore", message=".*invalid page offset.*")


# -------------------------
# Helpers
# -------------------------
FOV_RE = re.compile(r"(?:Position|F|[_-]P|[_-]F)?(\d+)", re.IGNORECASE)


def fov_from_name(fn):
    m = re.search(r"(?:Position|F)(\d+)", fn, re.IGNORECASE)
    if m:
        if "position" in fn.lower():
            return "Position{:03d}".format(int(m.group(1)))
        return "F{:04d}".format(int(m.group(1)))
    m = re.search(r"(\d+)", fn)
    if m:
        return "F{:04d}".format(int(m.group(1)))
    return "FUNKNOWN"


def safe_makedirs(p):
    os.makedirs(p, exist_ok=True)


def _parse_s3_url(url):
    """
    Parse s3://bucket/prefix into (bucket, prefix_without_leading_slash).
    Prefix may be "".
    """
    if not url.startswith("s3://"):
        raise ValueError("not an s3 url")
    rest = url[5:]
    parts = rest.split("/", 1)
    bucket = parts[0]
    prefix = parts[1] if len(parts) > 1 else ""
    prefix = prefix.lstrip("/")
    while prefix.endswith("/"):
        prefix = prefix[:-1]
    return bucket, prefix


def _normalize_s3_endpoint(url):
    """
    boto3 expects scheme://host[:port] with no URL path. Trailing slashes are stripped.
    A missing scheme defaults to https:// (matches typical TLS MinIO).
    """
    url = (url or "").strip()
    if not url:
        return url
    if not (url.startswith("http://") or url.startswith("https://")):
        url = "https://" + url
    url = url.rstrip("/")
    if urlparse is not None:
        parsed = urlparse(url)
        if parsed.path not in ("", "/"):
            raise ValueError(
                "S3 endpoint must be scheme://host[:port] only (no path after host); got {!r}. "
                "Example: https://143.48.220.234".format(url)
            )
    return url


def _merge_no_proxy_for_host(host):
    """
    Route MinIO host around HTTP(S)_PROXY (proxies often break S3 path-style and return 400/404 HTML).
    """
    if not host:
        return
    for var in ("NO_PROXY", "no_proxy"):
        cur = os.environ.get(var, "")
        parts = [p.strip() for p in cur.split(",") if p.strip()]
        if host in parts:
            continue
        parts.append(host)
        os.environ[var] = ",".join(parts)


def _backend_object_rel(path):
    """
    Convert backend path:
      /.../minio/data/<bucket>/<key>
    into:
      <bucket>/<key>
    Returns None if marker not present.
    """
    norm = os.path.abspath(path).replace("\\", "/")
    marker = "/minio/data/"
    i = norm.find(marker)
    if i < 0:
        return None
    rel = norm[i + len(marker):].lstrip("/")
    return rel if rel else None


# -------------------------
# Timeout wrapper (Linux)
# -------------------------
class _Timeout(Exception):
    pass


def _alarm_handler(signum, frame):
    raise _Timeout()


def with_timeout(seconds, fn, *a, **kw):
    """
    Linux-only timeout using SIGALRM / ITIMER_REAL.
    Works on Linux. Must run in main thread.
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
    """
    Small read to nudge s3fs/fuse into fetching metadata blocks.
    Helps reduce transient short-page-list behavior.
    """
    try:
        f = open(path, "rb")
        try:
            f.read(nbytes)
        finally:
            f.close()
    except Exception:
        pass


# -------------------------
# S3 / MinIO access
# -------------------------
def _import_boto3():
    try:
        import boto3
        import urllib3
        from botocore.config import Config as BotoConfig
        from botocore.exceptions import ClientError
        return boto3, urllib3, BotoConfig, ClientError
    except Exception as e:
        raise RuntimeError(
            "MinIO/S3 access requires boto3/botocore. Install into your venv: `pip install boto3`. "
            "Import error: {}".format(repr(e))
        )


def _get_s3_client(args, logger=None):
    boto3, urllib3, BotoConfig, _ = _import_boto3()

    endpoint = _normalize_s3_endpoint(args.s3_endpoint)
    if not endpoint:
        raise RuntimeError("S3 endpoint is empty")

    if args.s3_no_proxy_merge:
        host = None
        if urlparse is not None:
            host = urlparse(endpoint).hostname
        _merge_no_proxy_for_host(host)

    cfg = BotoConfig(
        signature_version="s3v4",
        s3={"addressing_style": args.s3_addressing_style},
        connect_timeout=30,
        read_timeout=600,
        retries={"max_attempts": 6, "mode": "standard"},
    )

    # verify can be:
    #  - False
    #  - True
    #  - path to CA bundle
    verify_param = True
    if args.s3_ca_bundle:
        verify_param = args.s3_ca_bundle
    else:
        verify_param = bool(int(args.s3_verify_tls))

    if isinstance(verify_param, str) and verify_param:
        if not os.path.isfile(verify_param):
            raise RuntimeError(
                "MINIO_CA_BUNDLE points to a missing file: {!r}. "
                "Either create it, set it to a valid PEM, or unset MINIO_CA_BUNDLE and use MINIO_VERIFY_TLS=0.".format(
                    verify_param
                )
            )

    if not verify_param:
        try:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass

    if logger:
        logger(
            "S3_INIT endpoint={!r} region={} addressing={} verify={!r} NO_PROXY={!r}\n".format(
                endpoint,
                args.s3_region,
                args.s3_addressing_style,
                verify_param,
                os.environ.get("NO_PROXY", os.environ.get("no_proxy", "")),
            )
        )

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=args.s3_access_key,
        aws_secret_access_key=args.s3_secret_key,
        region_name=args.s3_region,
        verify=verify_param,
        config=cfg,
    )


def _s3_list_keys(s3, bucket, prefix):
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []):
            k = obj.get("Key")
            if k:
                yield k
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")


def _s3_prefix_exists(s3, bucket, prefix):
    resp = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
    return bool(resp.get("Contents"))


class S3RangeReader(object):
    """
    Seekable file-like object backed by S3 GET range requests.
    Lets tifffile do random access without downloading the whole object.
    """

    def __init__(self, s3_client, bucket, key, block_size=8 * 1024 * 1024, max_blocks=8, logger=None):
        self._s3 = s3_client
        self._bucket = bucket
        self._key = key
        self._block_size = int(block_size)
        self._max_blocks = int(max_blocks)
        self._pos = 0
        self._cache = {}  # block_index -> bytes
        self._lru = []    # block_index order
        self._logger = logger
        self.name = "s3://{}/{}".format(bucket, key)

        head = self._s3.head_object(Bucket=bucket, Key=key)
        self._size = int(head.get("ContentLength", 0))

    def close(self):
        return

    def tell(self):
        return self._pos

    def seek(self, offset, whence=0):
        if whence == 0:
            newpos = int(offset)
        elif whence == 1:
            newpos = int(self._pos + offset)
        elif whence == 2:
            newpos = int(self._size + offset)
        else:
            raise ValueError("invalid whence")
        if newpos < 0:
            newpos = 0
        self._pos = newpos
        return self._pos

    def _touch(self, block_index):
        try:
            self._lru.remove(block_index)
        except Exception:
            pass
        self._lru.append(block_index)
        while len(self._lru) > self._max_blocks:
            ev = self._lru.pop(0)
            try:
                del self._cache[ev]
            except Exception:
                pass

    def _get_block(self, block_index):
        if block_index in self._cache:
            self._touch(block_index)
            return self._cache[block_index]

        start = block_index * self._block_size
        if start >= self._size:
            data = b""
        else:
            end = min(self._size - 1, start + self._block_size - 1)
            rng = "bytes={}-{}".format(start, end)
            if self._logger:
                self._logger("S3_RANGE {} {}\n".format(self.name, rng))
            resp = self._s3.get_object(Bucket=self._bucket, Key=self._key, Range=rng)
            body = resp["Body"]
            try:
                data = body.read()
            finally:
                try:
                    body.close()
                except Exception:
                    pass

        self._cache[block_index] = data
        self._touch(block_index)
        return data

    def read(self, n=-1):
        if n is None:
            n = -1
        if n < 0:
            n = self._size - self._pos
        if n <= 0:
            return b""
        if self._pos >= self._size:
            return b""

        remaining = int(n)
        out = []
        while remaining > 0 and self._pos < self._size:
            block_index = int(self._pos // self._block_size)
            block_off = int(self._pos - block_index * self._block_size)
            blk = self._get_block(block_index)
            if not blk:
                break
            take = min(remaining, len(blk) - block_off)
            if take <= 0:
                break
            out.append(blk[block_off:block_off + take])
            self._pos += take
            remaining -= take
        return b"".join(out)


def _download_s3_object(s3, bucket, key, dest_path):
    """
    Full download. Only for debugging/small objects.
    """
    _, _, _, ClientError = _import_boto3()

    tmp = dest_path + ".part"
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except Exception:
        pass

    try:
        s3.download_file(bucket, key, tmp)
        os.rename(tmp, dest_path)
        return dest_path, None
    except ClientError as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return None, repr(e)
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return None, repr(e)


def open_stack_for_read(src_path, args, s3_holder, stage_root, logger):
    """
    Returns:
      (src, close_fn, None) on success
      (None, None, errstr) on failure
    """
    if os.path.isfile(src_path):
        try:
            f = open(src_path, "rb")
            return f, f.close, None
        except Exception as e:
            return None, None, "open_failed({}): {}".format(src_path, repr(e))

    bucket = None
    key = None

    if isinstance(src_path, str) and src_path.startswith("s3://"):
        try:
            bucket, key = _parse_s3_url(src_path)
        except Exception:
            return None, None, "invalid s3 url: {}".format(src_path)
    elif os.path.isdir(src_path) and os.path.exists(os.path.join(src_path, "xl.meta")):
        rel = _backend_object_rel(src_path)
        if rel and ("/" in rel):
            bucket, key = rel.split("/", 1)

    if bucket and key:
        if s3_holder["client"] is None:
            s3_holder["client"] = _get_s3_client(args, logger=logger)
        s3 = s3_holder["client"]

        if args.s3_read_mode == "download":
            # Full download (debug only; will be extremely slow/expensive for full dataset).
            local_path = os.path.join(stage_root, bucket, key)
            local_dir = os.path.dirname(local_path)
            safe_makedirs(local_dir)
            if os.path.exists(local_path):
                try:
                    f = open(local_path, "rb")
                    return f, f.close, None
                except Exception as e:
                    return None, None, "open_failed({}): {}".format(local_path, repr(e))

            if logger:
                logger("S3_DOWNLOAD s3://{}/{} -> {}\n".format(bucket, key, local_path))
            lp, err = _download_s3_object(s3, bucket, key, local_path)
            if lp is None:
                return None, None, "s3_download_failed(s3://{}/{}): {}".format(bucket, key, err)
            try:
                f = open(lp, "rb")
                return f, f.close, None
            except Exception as e:
                return None, None, "open_failed({}): {}".format(lp, repr(e))

        # Default: range reader
        try:
            rr = S3RangeReader(
                s3, bucket, key,
                block_size=int(args.s3_range_block_bytes),
                max_blocks=int(args.s3_range_max_blocks),
                logger=None,
            )
            return rr, rr.close, None
        except Exception as e:
            return None, None, "s3_open_failed(s3://{}/{}): {}".format(bucket, key, repr(e))

    return None, None, "not a readable tif file or s3 object: {}".format(src_path)


# -------------------------
# TIFF page reading
# -------------------------
def read_page_u16_best_effort(tif_src, page0, retries=5, backoff_s=0.1, timeout_s=20.0):
    """
    Best-effort random access to a given page index in a TIFF stack.

    Returns:
      (img_u16, None) on success
      (None, errstr)  on failure
    """
    last_err = None

    def _peek_magic():
        try:
            old = None
            try:
                old = tif_src.tell()
            except Exception:
                old = None
            try:
                try:
                    tif_src.seek(0)
                except Exception:
                    pass
                b = tif_src.read(16)
                return b, old
            finally:
                if old is not None:
                    try:
                        tif_src.seek(old)
                    except Exception:
                        pass
        except Exception:
            return None, None

    def _read_once():
        tf = None
        try:
            tf = t.TiffFile(tif_src)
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
            if "TiffFileError" in last_err or "not a TIFF" in last_err:
                b, _ = _peek_magic()
                if b is not None:
                    try:
                        hx = b.hex()
                    except Exception:
                        hx = str(b)
                    last_err = "{} magic={}".format(last_err, hx)

        time.sleep(backoff_s * (1.0 + 0.6 * attempt))

    return None, "read_failed(p{}): {}".format(page0, last_err)


def run(cmd, logger=None):
    if logger:
        logger("RUN: {}\n".format(" ".join(cmd)))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out = []
    for line in iter(p.stdout.readline, b""):
        if not line:
            break
        try:
            s = line.decode("utf-8", "replace")
        except Exception:
            s = str(line)
        out.append(s)
        if logger:
            logger(s)
    rc = p.wait()
    return rc, "".join(out)


# -------------------------
# Main
# -------------------------
def main():
    ap = argparse.ArgumentParser(
        description="One Z-slice job: extract tiles for slice, stitch, compress JP2, cleanup."
    )
    ap.add_argument("input_root", help="filesystem path or s3://bucket/prefix")
    ap.add_argument("out_root", help="output root (filesystem)")
    ap.add_argument("--group", required=True, help="e.g. A3")
    ap.add_argument("--wl", required=True, help="e.g. ch03/ch04")
    ap.add_argument("--slice", type=int, required=True, help="1-based slice index")
    ap.add_argument("--dataset_xml", required=True, help="BigStitcher XML path")
    ap.add_argument("--log_root", default="", help="Override log root (defaults to out_root)")
    ap.add_argument("--input_subdir", default="", help="Optional subdir under group (e.g. round1)")
    ap.add_argument("--output_layout", default="legacy", choices=["legacy", "stitched_outputs"])
    ap.add_argument("--keep_tiff", type=int, default=0)

    ap.add_argument("--xml_channel", type=int, default=0)
    ap.add_argument("--force_offset", type=int, default=0)
    ap.add_argument("--overlap", default="max", choices=["overwrite", "max", "blend"])
    ap.add_argument("--feather_px", type=int, default=200)
    ap.add_argument("--flatfield_profile", default="", help="Path to 2D flat-field profile (.npy)")
    ap.add_argument("--tile_crop", default="", help="Crop each input tile: y0,y1,x0,x1")

    ap.add_argument("--page_timeout", type=float, default=25.0)
    ap.add_argument("--retries", type=int, default=5)
    ap.add_argument("--backoff", type=float, default=0.2)

    ap.add_argument("--work_root", default="/tmp/_zslice_work")
    ap.add_argument("--tmp_root", default="/tmp/_zslice_tmp")
    ap.add_argument("--keep_work", action="store_true")
    ap.add_argument("--keep_tmp", action="store_true")
    ap.add_argument("--skip_existing_tiles", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--dry_run", action="store_true")

    ap.add_argument("--stitcher_py", default="./stitcher.py")
    ap.add_argument("--kdu_script", default="./stitchTIF_JP2.sh")
    ap.add_argument("--kdu_threads", type=int, default=16)

    ap.add_argument("--min_ok_frac", type=float, default=0.98)
    ap.add_argument("--direct_from_stacks", action="store_true")

    # MinIO/S3 config
    ap.add_argument("--s3_endpoint", default=os.getenv("MINIO_ENDPOINT", ""))
    ap.add_argument("--s3_access_key", default=os.getenv("MINIO_ACCESS_KEY", ""))
    ap.add_argument("--s3_secret_key", default=os.getenv("MINIO_SECRET_KEY", ""))
    ap.add_argument("--s3_region", default=os.getenv("MINIO_REGION", "us-east-1"))
    ap.add_argument("--s3_verify_tls", type=int, default=int(os.getenv("MINIO_VERIFY_TLS", "0")))
    ap.add_argument("--s3_ca_bundle", default=os.getenv("MINIO_CA_BUNDLE", ""))
    ap.add_argument("--s3_addressing_style", default=os.getenv("MINIO_ADDRESSING_STYLE", "path"),
                    choices=["path", "virtual"])
    ap.add_argument("--s3_no_proxy_merge", type=int, default=int(os.getenv("MINIO_NO_PROXY_MERGE", "1")))
    ap.add_argument("--s3_read_mode", default=os.getenv("MINIO_READ_MODE", "range"),
                    choices=["range", "download"],
                    help="range=use S3 range reads (recommended); download=full download (debug only)")
    ap.add_argument("--s3_range_block_bytes", type=int, default=int(os.getenv("MINIO_RANGE_BLOCK_BYTES", str(8 * 1024 * 1024))))
    ap.add_argument("--s3_range_max_blocks", type=int, default=int(os.getenv("MINIO_RANGE_MAX_BLOCKS", "8")))
    ap.add_argument("--stage_root", default=os.getenv("MINIO_STAGE_ROOT", ""),
                    help="Where to store staged TIFFs when MINIO_READ_MODE=download (default: TMP_ROOT/_staged_tifs)")

    args = ap.parse_args()

    is_s3_root = isinstance(args.input_root, str) and args.input_root.startswith("s3://")
    s3_bucket = None
    s3_prefix = None

    if is_s3_root:
        s3_bucket, s3_prefix = _parse_s3_url(args.input_root)
        group_prefix = "/".join([p for p in [s3_prefix, args.group, args.input_subdir] if p])
        wl_prefix = "/".join([p for p in [group_prefix, args.wl] if p])
        in_dir = "s3://{}/{}".format(s3_bucket, wl_prefix)
        scan_dir = "s3://{}/{}".format(s3_bucket, group_prefix)
        recursive_scan = True
        print("INFO: s3 input root; scanning under {} (bucket={})".format(scan_dir, s3_bucket))
    else:
        base_root = os.path.abspath(args.input_root)
        group_dir = os.path.join(base_root, args.group)
        if args.input_subdir:
            group_dir = os.path.join(group_dir, args.input_subdir)
        wl_dir = os.path.join(group_dir, args.wl)
        if os.path.isdir(wl_dir):
            in_dir = wl_dir
            scan_dir = wl_dir
            recursive_scan = False
        elif os.path.isdir(group_dir):
            in_dir = wl_dir
            scan_dir = group_dir
            recursive_scan = True
            if args.input_subdir:
                print("INFO: scanning under {} (input_subdir={})".format(group_dir, args.input_subdir))
            else:
                print("WARN: missing input folder {}, falling back to recursive scan under {}".format(wl_dir, group_dir))
        elif os.path.isdir(base_root):
            in_dir = base_root
            scan_dir = base_root
            recursive_scan = True
            print("INFO: scanning directly under base input root: {}".format(base_root))
        else:
            print("ERROR: missing input folder:", group_dir)
            return 2

    slice_tag = "slice{:04d}".format(args.slice)
    out_root_abs = os.path.abspath(args.out_root)
    if args.output_layout == "stitched_outputs":
        jp2_dir = os.path.join(out_root_abs, args.group, "JP2")
        tiff_dir = os.path.join(out_root_abs, args.group, "TIFF")
    else:
        jp2_dir = os.path.join(out_root_abs, args.group, args.wl)
        tiff_dir = jp2_dir

    safe_makedirs(jp2_dir)
    if args.keep_tiff:
        safe_makedirs(tiff_dir)

    out_jp2 = os.path.join(jp2_dir, "{}_{}_{}_stitched.jp2".format(args.group, args.wl, slice_tag))
    final_tiff = os.path.join(tiff_dir, "{}_{}_{}_stitched.tif".format(args.group, args.wl, slice_tag))

    if os.path.exists(out_jp2) and (not args.overwrite):
        print("SKIP: exists:", out_jp2)
        return 0

    log_root = os.path.abspath(args.log_root) if args.log_root else os.path.abspath(args.out_root)
    log_dir = os.path.join(log_root, "_logs", args.group, args.wl)
    safe_makedirs(log_dir)
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(log_dir, "zslice_{}_{}_{}.log".format(args.wl, slice_tag, ts))
    lf = open(log_path, "w")

    def log(s):
        sys.stdout.write(s)
        lf.write(s)
        lf.flush()

    log("INPUT_DIR={}\n".format(in_dir))
    if recursive_scan:
        log("SCAN_DIR={} (recursive)\n".format(scan_dir))
    log("OUT_JP2={}\n".format(out_jp2))
    log("SLICE_TAG={}\n".format(slice_tag))
    log("DRY_RUN={}\n".format(args.dry_run))
    log("RETRIES={} BACKOFF={} PAGE_TIMEOUT={}\n".format(args.retries, args.backoff, args.page_timeout))
    log("KDU_THREADS={}\n".format(args.kdu_threads))
    log("OVERLAP={}\n".format(args.overlap))
    log("XML_CHANNEL={} FORCE_OFFSET={}\n".format(args.xml_channel, args.force_offset))
    log("DIRECT_FROM_STACKS={}\n".format(int(args.direct_from_stacks)))
    log("SKIP_EXISTING_TILES={}\n".format(int(args.skip_existing_tiles)))
    log("OUTPUT_LAYOUT={} KEEP_TIFF={}\n".format(args.output_layout, int(bool(args.keep_tiff))))
    if is_s3_root:
        log("S3 endpoint={} verify_tls={} ca_bundle={} mode={}\n".format(
            args.s3_endpoint, int(bool(int(args.s3_verify_tls))), args.s3_ca_bundle or "<none>", args.s3_read_mode
        ))
    log("\n")

    tmp_root = os.path.abspath(args.tmp_root)
    safe_makedirs(tmp_root)

    # For "download" mode, we need somewhere to put files.
    base_stage = args.stage_root.strip() if isinstance(args.stage_root, str) else ""
    if base_stage:
        base_stage = os.path.abspath(base_stage)
    else:
        base_stage = os.path.join(tmp_root, "_staged_tifs")
    stage_root = os.path.join(base_stage, "{}_{}".format(args.group, args.wl))
    safe_makedirs(stage_root)

    # gather all stacks
    stacks = []
    s3_holder = {"client": None}

    try:
        if is_s3_root:
            s3 = _get_s3_client(args, logger=log)
            s3_holder["client"] = s3

            wl_token = (args.wl or "").lower()
            wl_prefix = wl_prefix + "/" if wl_prefix else ""
            group_prefix = group_prefix + "/" if group_prefix else ""

            use_prefix = None
            if wl_prefix and _s3_prefix_exists(s3, s3_bucket, wl_prefix):
                use_prefix = wl_prefix
            else:
                use_prefix = group_prefix

            for k in _s3_list_keys(s3, s3_bucket, use_prefix):
                low = k.lower()
                if not (low.endswith(".tif") or low.endswith(".tiff")):
                    continue
                if wl_token and (wl_token not in low):
                    continue
                stacks.append("s3://{}/{}".format(s3_bucket, k))

        elif recursive_scan:
            wl_token = (args.wl or "").lower()
            # Check for Zarr stores
            zarr_stores = glob.glob(os.path.join(scan_dir, "Position*.zarr")) + glob.glob(os.path.join(scan_dir, "*", "Position*.zarr"))
            if zarr_stores:
                stacks.extend(zarr_stores)
            exts = ("tif", "tiff", "TIF", "TIFF")
            wl_pats = []
            any_pats = []
            if wl_token:
                for ext in exts:
                    wl_pats.append(os.path.join(scan_dir, "Position*", "*{}*.{}".format(wl_token, ext)))
            for ext in exts:
                any_pats.append(os.path.join(scan_dir, "Position*", "*.{}".format(ext)))

            if wl_pats:
                for pat in wl_pats:
                    stacks.extend(glob.glob(pat))
            if not stacks:
                for pat in any_pats:
                    stacks.extend(glob.glob(pat))

            if not stacks:
                for root, _, files in os.walk(scan_dir):
                    for fn in files:
                        low = fn.lower()
                        if not (low.endswith(".tif") or low.endswith(".tiff")):
                            continue
                        if wl_token and (wl_token not in low):
                            continue
                        stacks.append(os.path.join(root, fn))
        else:
            for ent in os.scandir(scan_dir):
                if ent.is_dir() and ent.name.endswith(".zarr"):
                    stacks.append(ent.path)
                    continue
                if not ent.is_file():
                    continue
                low = ent.name.lower()
                if low.endswith(".tif") or low.endswith(".tiff"):
                    stacks.append(ent.path)
    except Exception as e:
        log("ERROR: cannot scan input dir: {} err={}\n".format(scan_dir, str(e)))
        lf.close()
        return 3

    stacks = sorted(set(stacks))
    if not stacks:
        log("ERROR: no .tif or .zarr stacks found under {}\n".format(scan_dir))
        lf.close()
        return 3

    work_slice_root = None
    if not args.direct_from_stacks:
        work_slice_root = os.path.join(os.path.abspath(args.work_root), "{}_{}".format(args.group, slice_tag), args.wl)
        safe_makedirs(work_slice_root)

        page0 = args.slice - 1
        ok = 0
        miss = 0

        def _extract_tile(p):
            base = os.path.basename(p)
            fov = fov_from_name(base)
            out_fov_dir = os.path.join(work_slice_root, fov)
            safe_makedirs(out_fov_dir)

            stem = os.path.splitext(base)[0]
            out_tile = os.path.join(out_fov_dir, "{}_{}.tif".format(stem, slice_tag))

            if args.skip_existing_tiles and os.path.exists(out_tile):
                return True, base, "skipped"

            is_zarr = p.endswith(".zarr") or os.path.exists(os.path.join(p, "zarr.json"))
            if is_zarr:
                try:
                    from zarr_reader import read_zarr_slice
                    img = read_zarr_slice(p, page0)
                    err = None
                except Exception as ze:
                    img = None
                    err = "zarr_read_failed: {}".format(str(ze))
            else:
                src, close_fn, open_err = open_stack_for_read(p, args, s3_holder, stage_root, log)
                if src is None:
                    return False, base, open_err
                try:
                    img, err = read_page_u16_best_effort(
                        src, page0,
                        retries=args.retries,
                        backoff_s=args.backoff,
                        timeout_s=args.page_timeout
                    )
                finally:
                    try:
                        if close_fn:
                            close_fn()
                    except Exception:
                        pass

            if img is None:
                return False, base, err

            try:
                t.imwrite(out_tile, img)
                return True, base, "ok"
            except Exception as e:
                return False, base, "FAIL_WRITE {}: {} err={}".format(base, out_tile, str(e))

        extract_threads = int(os.environ.get("EXTRACT_THREADS", "16"))
        if extract_threads > 1 and len(stacks) > 1:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            with ThreadPoolExecutor(max_workers=min(extract_threads, len(stacks))) as pool:
                futures = {pool.submit(_extract_tile, p): p for p in stacks}
                for fut in as_completed(futures):
                    ok_status, base, msg = fut.result()
                    if ok_status:
                        ok += 1
                    else:
                        miss += 1
                        log("MISS {} ({}): {}\n".format(slice_tag, base, msg))
        else:
            for p in stacks:
                ok_status, base, msg = _extract_tile(p)
                if ok_status:
                    ok += 1
                else:
                    miss += 1
                    log("MISS {} ({}): {}\n".format(slice_tag, base, msg))

        log("EXTRACT_DONE slice={} ok_tiles={} missing_tiles={} total_stacks={}\n".format(
            args.slice, ok, miss, len(stacks)
        ))

        min_ok = int(max(10, args.min_ok_frac * len(stacks)))
        if ok < min_ok:
            log("ERROR: too many missing tiles for {} (ok {} / {}). Aborting slice.\n".format(
                slice_tag, ok, len(stacks)
            ))
            lf.close()
            return 7

    stitched_tif = os.path.join(os.path.abspath(args.work_root), "{}_{}_{}_stitched.tif".format(args.group, args.wl, slice_tag))

    stitch_cmd = [
        sys.executable, os.path.abspath(args.stitcher_py),
        "--xml", os.path.abspath(args.dataset_xml),
        "--xml_channel", str(args.xml_channel),
        "--force_offset", str(args.force_offset),
        "--slice_tag", slice_tag,
        "--out", stitched_tif,
        "--tmp", tmp_root,
        "--overlap", args.overlap,
        "--feather_px", str(args.feather_px),
        "--log", log_path.replace(".log", "_stitcher.log"),
        "--min_ok_frac", str(args.min_ok_frac),
    ]

    if args.tile_crop:
        stitch_cmd += ["--tile_crop", args.tile_crop]

    if getattr(args, "flatfield_profile", None):
        stitch_cmd += ["--flatfield_profile", os.path.abspath(args.flatfield_profile)]

    if args.direct_from_stacks:
        log("ERROR: direct_from_stacks is not supported with MinIO backend paths; use DIRECT_FROM_STACKS=0.\n")
        lf.close()
        return 9
    else:
        stitch_cmd += ["--root", work_slice_root]

    if args.dry_run:
        stitch_cmd += ["--dry_run"]

    rc, _ = run(stitch_cmd, logger=log)
    if rc != 0:
        log("ERROR: stitcher failed rc={}\n".format(rc))
        lf.close()
        return 4

    if args.dry_run:
        log("DRY_RUN done (no jp2 written). Log={}\n".format(log_path))
        lf.close()
        return 0

    if not os.path.exists(stitched_tif):
        log("ERROR: stitched tif missing: {}\n".format(stitched_tif))
        lf.close()
        return 5

    kdu_cmd = [os.path.abspath(args.kdu_script), stitched_tif, out_jp2, str(args.kdu_threads)]
    rc, _ = run(kdu_cmd, logger=log)
    if rc != 0:
        log("ERROR: kdu compress failed rc={}\n".format(rc))
        lf.close()
        return 6

    try:
        if (not args.keep_work) and work_slice_root is not None:
            work_parent = os.path.dirname(work_slice_root)
            shutil.rmtree(work_parent, ignore_errors=True)

        if args.keep_tiff:
            try:
                shutil.move(stitched_tif, final_tiff)
                log("KEEP_TIFF: {}\n".format(final_tiff))
            except Exception as e:
                log("WARN: failed to keep_tiff ({}): {}\n".format(final_tiff, str(e)))
        else:
            try:
                os.remove(stitched_tif)
            except Exception:
                pass

        if not args.keep_tmp:
            for fn in os.listdir(tmp_root):
                if (args.group in fn) and (args.wl in fn) and (slice_tag in fn) and fn.endswith(".memmap"):
                    try:
                        os.remove(os.path.join(tmp_root, fn))
                    except Exception:
                        pass
    except Exception as e:
        log("WARN: cleanup error: {}\n".format(str(e)))

    log("OK: wrote {}\n".format(out_jp2))
    log("LOG: {}\n".format(log_path))
    lf.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
