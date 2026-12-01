#!/usr/bin/env python3
"""Check expected pipeline outputs for one group/channel."""

import argparse
import re
from pathlib import Path


SLICE_RE = re.compile(r"slice(\d{4})")


def slice_num(path):
    match = SLICE_RE.search(path.name)
    return int(match.group(1)) if match else None


def collect_slices(root, group, ch, subdir, suffix):
    path = Path(root) / group / subdir
    if not path.is_dir():
        return path, set()
    slices = set()
    for p in path.glob(f"*_{ch}_slice*_{suffix}"):
        z = slice_num(p)
        if z is not None:
            slices.add(z)
    return path, slices


def collect_swc_slices(path):
    path = Path(path)
    if not path.is_dir():
        return path, set()
    slices = set()
    for p in path.glob("*.swc"):
        z = slice_num(p)
        if z is not None:
            slices.add(z)
    return path, slices


def report(name, path, found, expected):
    missing = sorted(expected - found)
    extra = sorted(found - expected)
    print(f"{name}: {path}")
    print(f"  found={len(found)} expected={len(expected)}")
    print(f"  missing={len(missing)} first10={missing[:10]}")
    print(f"  extra={len(extra)} first10={extra[:10]}")
    return not missing


def main():
    ap = argparse.ArgumentParser(description="Check stitched image, mosaic, and SWC output counts.")
    ap.add_argument("--out_root", required=True)
    ap.add_argument("--group", required=True)
    ap.add_argument("--ch", required=True)
    ap.add_argument("--expected_slices", type=int, default=271)
    ap.add_argument("--z_start", type=int, default=None)
    ap.add_argument("--z_end", type=int, default=None)
    ap.add_argument("--mosaic_root", default="")
    ap.add_argument("--swc_slice_dir", default="")
    ap.add_argument("--require_tiff", action="store_true")
    ap.add_argument("--require_jp2", action="store_true")
    ap.add_argument("--require_mosaic", action="store_true")
    ap.add_argument("--require_swc", action="store_true")
    args = ap.parse_args()

    if args.z_start is not None and args.z_end is not None:
        expected = set(range(args.z_start, args.z_end + 1))
    else:
        expected = set(range(1, args.expected_slices + 1))
    ok = True

    jp2_path, jp2 = collect_slices(args.out_root, args.group, args.ch, "JP2", "stitched.jp2")
    tiff_path, tiff = collect_slices(args.out_root, args.group, args.ch, "TIFF", "stitched.tif")

    if args.require_jp2 or jp2:
      ok = report("JP2", jp2_path, jp2, expected) and ok
    else:
      print(f"JP2: {jp2_path} (not checked; no files found and not required)")

    if args.require_tiff or tiff:
      ok = report("TIFF", tiff_path, tiff, expected) and ok
    else:
      print(f"TIFF: {tiff_path} (not checked; no files found and not required)")

    if args.mosaic_root:
        m_jp2_path, m_jp2 = collect_slices(args.mosaic_root, args.group, args.ch, "JP2", "mosaic_corrected.jp2")
        m_tiff_path, m_tiff = collect_slices(args.mosaic_root, args.group, args.ch, "TIFF", "mosaic_corrected.tif")
        if args.require_mosaic or m_jp2:
            ok = report("MOSAIC_JP2", m_jp2_path, m_jp2, expected) and ok
        else:
            print(f"MOSAIC_JP2: {m_jp2_path} (not checked; no files found and not required)")
        if args.require_mosaic or m_tiff:
            ok = report("MOSAIC_TIFF", m_tiff_path, m_tiff, expected) and ok
        else:
            print(f"MOSAIC_TIFF: {m_tiff_path} (not checked; no files found and not required)")

    if args.swc_slice_dir:
        swc_path, swc = collect_swc_slices(args.swc_slice_dir)
        if args.require_swc or swc:
            ok = report("SWC", swc_path, swc, expected) and ok
        else:
            print(f"SWC: {swc_path} (not checked; no files found and not required)")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
