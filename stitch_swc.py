#!/usr/bin/env python3
"""
Stitch per-position SWC detections into the same mosaic coordinate frame as
stitcher.py outputs.

For Position-style datasets:
  Position001_scaled.swc -> XML tile 0
  Position002_scaled.swc -> XML tile 1
  ...

For microscope field-style datasets:
  *_F0000_*_skeletons.swc -> XML tile 0 when --position_base 0 is used
  *_F0001_*_skeletons.swc -> XML tile 1 when --position_base 0 is used
  ...

The default placement mode matches stitcher.py's default image placement:
integer floor(tx - mosaic_min_x), floor(ty - mosaic_min_y).
"""

import argparse
import math
import re
import sys
from pathlib import Path

from bigstitcher_xml import load_bigstitcher_translations

POS_RE = re.compile(r"Position(\d+)", re.IGNORECASE)
FIELD_RE = re.compile(r"(?:^|_)F(\d+)(?:_|$)", re.IGNORECASE)


def position_from_path(path):
    match = POS_RE.search(path.name)
    if match:
        return int(match.group(1))
    match = FIELD_RE.search(path.name)
    if match:
        return int(match.group(1))
    return None


def swc_files(swc_dir, pattern):
    return sorted(p for p in Path(swc_dir).glob(pattern) if p.is_file())


def read_swc_nodes(path):
    comments = []
    nodes = []
    with open(path, "r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                comments.append(stripped)
                continue
            parts = stripped.split()
            if len(parts) < 7:
                raise ValueError("{}:{} has fewer than 7 SWC columns".format(path, lineno))
            try:
                node = {
                    "id": int(float(parts[0])),
                    "type": int(float(parts[1])),
                    "x": float(parts[2]),
                    "y": float(parts[3]),
                    "z": float(parts[4]),
                    "radius": float(parts[5]),
                    "parent": int(float(parts[6])),
                    "extra": parts[7:],
                }
            except ValueError as exc:
                raise ValueError("{}:{} invalid SWC numeric value: {}".format(path, lineno, exc))
            nodes.append(node)
    return comments, nodes


def fmt_float(value):
    return "{:.6f}".format(value).rstrip("0").rstrip(".")


def write_combined_swc(out_path, rows, header):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        for line in header:
            f.write("# {}\n".format(line))
        for row in rows:
            fields = [
                str(row["id"]),
                str(row["type"]),
                fmt_float(row["x"]),
                fmt_float(row["y"]),
                fmt_float(row["z"]),
                fmt_float(row["radius"]),
                str(row["parent"]),
            ]
            fields.extend(row["extra"])
            f.write(" ".join(fields) + "\n")


def z_to_slice(z, mode, offset):
    value = z + offset
    if mode == "floor":
        return int(math.floor(value))
    if mode == "ceil":
        return int(math.ceil(value))
    return int(round(value))


def write_slice_swcs(out_dir, rows, header, z_start, z_end, mode, offset, prefix):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    by_slice = {z: [] for z in range(z_start, z_end + 1)}
    for row in rows:
        slice_num = z_to_slice(row["z"], mode, offset)
        if slice_num in by_slice:
            by_slice[slice_num].append(row)

    written = 0
    for slice_num in range(z_start, z_end + 1):
        slice_rows = []
        id_map = {}
        next_id = 1
        for row in by_slice[slice_num]:
            id_map[row["id"]] = next_id
            next_id += 1

        for row in by_slice[slice_num]:
            parent = row["parent"]
            slice_row = dict(row)
            slice_row["id"] = id_map[row["id"]]
            slice_row["parent"] = id_map[parent] if parent in id_map else -1
            slice_rows.append(slice_row)

        out_path = out_dir / "{}_slice{:04d}.swc".format(prefix, slice_num)
        slice_header = list(header)
        slice_header.append("slice={} z_to_slice={} z_offset={} nodes={}".format(
            slice_num, mode, offset, len(slice_rows)
        ))
        write_combined_swc(out_path, slice_rows, slice_header)
        written += 1

    return written


def main():
    ap = argparse.ArgumentParser(description="Stitch per-tile SWC files with BigStitcher tile translations.")
    ap.add_argument("--swc_dir", required=True, help="Directory containing per-tile SWC files")
    ap.add_argument("--xml", required=True, help="BigStitcher dataset XML")
    ap.add_argument("--out", default="", help="Optional combined stitched SWC output path")
    ap.add_argument("--pattern", default="Position*_scaled.swc", help="Input SWC glob under --swc_dir")
    ap.add_argument("--xml_channel", type=int, default=0, help="XML channel to read transforms from")
    ap.add_argument("--position_base", type=int, default=1,
                    help="XML tile = parsed tile id - position_base. Use 1 for Position001, 0 for F0000.")
    ap.add_argument("--origin", choices=("all_tiles", "swc_tiles", "none"), default="all_tiles",
                    help="Origin normalization. all_tiles matches full stitched mosaics.")
    ap.add_argument("--placement", choices=("integer", "subpixel"), default="integer",
                    help="integer matches stitcher.py default image placement")
    ap.add_argument("--scale_x", type=float, default=1.0, help="Scale SWC local x before stitching")
    ap.add_argument("--scale_y", type=float, default=1.0, help="Scale SWC local y before stitching")
    ap.add_argument("--scale_z", type=float, default=1.0, help="Scale SWC local z before output/slice splitting")
    ap.add_argument("--scale_radius", type=float, default=None,
                    help="Scale SWC radius. Defaults to max(scale_x, scale_y). Use 1 to preserve radius.")
    ap.add_argument("--apply_z_transform", action="store_true",
                    help="Also add XML Z translation to SWC z coordinates")
    ap.add_argument("--id_start", type=int, default=1, help="First output node id")
    ap.add_argument("--split_z_dir", default="", help="Optional output directory for one SWC per Z slice")
    ap.add_argument("--z_start", type=int, default=1, help="First slice number for --split_z_dir")
    ap.add_argument("--z_end", type=int, default=271, help="Last slice number for --split_z_dir")
    ap.add_argument("--z_to_slice", choices=("round", "floor", "ceil"), default="round",
                    help="How to convert SWC z coordinate to a slice number")
    ap.add_argument("--z_offset", type=float, default=0.0,
                    help="Added before z_to_slice. Use 1 if SWC z is 0-based and image slices are 1-based.")
    ap.add_argument("--slice_prefix", default="stitched", help="Prefix for split SWC filenames")
    args = ap.parse_args()
    if not args.out and not args.split_z_dir:
        ap.error("provide --out and/or --split_z_dir")

    tile_to_translation = load_bigstitcher_translations(args.xml, args.xml_channel)
    scale_radius = args.scale_radius
    if scale_radius is None:
        scale_radius = max(args.scale_x, args.scale_y)
    files = swc_files(args.swc_dir, args.pattern)
    if not files:
        print("ERROR: no SWC files found under {} matching {}".format(args.swc_dir, args.pattern), file=sys.stderr)
        return 2

    file_records = []
    for path in files:
        pos = position_from_path(path)
        if pos is None:
            print("WARN: skipping file without PositionNNN or F#### in name: {}".format(path), file=sys.stderr)
            continue
        tile = pos - args.position_base
        tr = tile_to_translation.get(tile)
        if tr is None:
            print("WARN: skipping {}, no XML transform for tile {}".format(path.name, tile), file=sys.stderr)
            continue
        file_records.append((path, pos, tile, tr))

    if not file_records:
        print("ERROR: no SWC files matched XML transforms", file=sys.stderr)
        return 3

    if args.origin == "none":
        origin_x = 0
        origin_y = 0
    else:
        origin_tiles = set(tile_to_translation) if args.origin == "all_tiles" else {r[2] for r in file_records}
        origin_x = min(int(math.floor(tile_to_translation[t][0])) for t in origin_tiles)
        origin_y = min(int(math.floor(tile_to_translation[t][1])) for t in origin_tiles)

    output_rows = []
    next_id = args.id_start
    total_nodes = 0
    skipped_empty = 0

    for path, pos, tile, (tx, ty, tz) in file_records:
        _, nodes = read_swc_nodes(path)
        if not nodes:
            skipped_empty += 1
            continue

        id_map = {}
        for node in nodes:
            id_map[node["id"]] = next_id
            next_id += 1

        if args.placement == "integer":
            dx = int(math.floor(tx - origin_x))
            dy = int(math.floor(ty - origin_y))
        else:
            dx = tx - origin_x
            dy = ty - origin_y
        dz = tz if args.apply_z_transform else 0.0

        for node in nodes:
            parent = node["parent"]
            output_rows.append({
                "id": id_map[node["id"]],
                "type": node["type"],
                "x": (node["x"] * args.scale_x) + dx,
                "y": (node["y"] * args.scale_y) + dy,
                "z": (node["z"] * args.scale_z) + dz,
                "radius": node["radius"] * scale_radius,
                "parent": id_map[parent] if parent in id_map else -1,
                "extra": node["extra"],
            })
            total_nodes += 1

    header = [
        "stitched from {}".format(Path(args.swc_dir).resolve()),
        "xml={}".format(Path(args.xml).resolve()),
        "xml_channel={} position_base={} origin={} placement={} scale=({},{},{}) scale_radius={} apply_z_transform={}".format(
            args.xml_channel,
            args.position_base,
            args.origin,
            args.placement,
            args.scale_x,
            args.scale_y,
            args.scale_z,
            scale_radius,
            int(args.apply_z_transform),
        ),
        "origin_x={} origin_y={}".format(origin_x, origin_y),
        "input_files={} stitched_files={} skipped_empty={} nodes={}".format(
            len(files), len(file_records), skipped_empty, total_nodes
        ),
    ]
    if args.out:
        write_combined_swc(args.out, output_rows, header)
        print("DONE: wrote {}".format(args.out))
    if args.split_z_dir:
        prefix = args.slice_prefix
        count = write_slice_swcs(
            args.split_z_dir,
            output_rows,
            header,
            args.z_start,
            args.z_end,
            args.z_to_slice,
            args.z_offset,
            prefix,
        )
        print("DONE: wrote {} per-slice SWCs under {}".format(count, args.split_z_dir))
    print("SWC files stitched: {} / {}".format(len(file_records) - skipped_empty, len(files)))
    print("Nodes written: {}".format(total_nodes))
    print("Origin: x={} y={} ({})".format(origin_x, origin_y, args.origin))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

