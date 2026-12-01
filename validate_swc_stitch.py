#!/usr/bin/env python3
"""Validate per-slice stitched SWCs against source SWCs and XML transforms."""

import argparse
import math
import re
from collections import Counter
from pathlib import Path

from bigstitcher_xml import load_bigstitcher_translations


POS_RE = re.compile(r"Position(\d+)", re.IGNORECASE)
FIELD_RE = re.compile(r"(?:^|_)F(\d+)(?:_|$)", re.IGNORECASE)
SLICE_RE = re.compile(r"slice(\d+)", re.IGNORECASE)


def parse_swc(path):
    rows = []
    bad = 0
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split()
            if len(parts) < 7:
                bad += 1
                continue
            try:
                rows.append((
                    int(float(parts[0])),
                    int(float(parts[1])),
                    float(parts[2]),
                    float(parts[3]),
                    float(parts[4]),
                    float(parts[5]),
                    int(float(parts[6])),
                ))
            except ValueError:
                bad += 1
    return rows, bad


def z_to_slice(z, mode, offset):
    value = z + offset
    if mode == "floor":
        return int(math.floor(value))
    if mode == "ceil":
        return int(math.ceil(value))
    return int(round(value))


def key(row):
    _, node_type, x, y, z, radius, _ = row
    return (
        node_type,
        round(x, 6),
        round(y, 6),
        round(z, 6),
        round(radius, 6),
    )


def position_from_path(path):
    match = POS_RE.search(path.name)
    if match:
        return int(match.group(1))
    match = FIELD_RE.search(path.name)
    return int(match.group(1)) if match else None


def slice_from_path(path):
    match = SLICE_RE.search(path.name)
    return int(match.group(1)) if match else None


def range_text(values):
    if not values:
        return "n/a"
    return "{:.3f}..{:.3f}".format(min(values), max(values))


def main():
    ap = argparse.ArgumentParser(description="Validate stitched per-slice SWCs.")
    ap.add_argument("--swc_dir", required=True, help="Source per-tile SWC directory")
    ap.add_argument("--slice_dir", required=True, help="Stitched per-slice SWC output directory")
    ap.add_argument("--xml", required=True, help="BigStitcher XML")
    ap.add_argument("--pattern", default="Position*_scaled.swc")
    ap.add_argument("--slice_pattern", default="A3_ch04_slice*.swc")
    ap.add_argument("--xml_channel", type=int, default=0)
    ap.add_argument("--position_base", type=int, default=1,
                    help="Use 1 for Position001-style names, 0 for F0000-style names")
    ap.add_argument("--origin", choices=("all_tiles", "swc_tiles", "none"), default="all_tiles")
    ap.add_argument("--placement", choices=("integer", "subpixel"), default="integer")
    ap.add_argument("--scale_x", type=float, default=9.0666666667)
    ap.add_argument("--scale_y", type=float, default=9.0666666667)
    ap.add_argument("--scale_z", type=float, default=2.0)
    ap.add_argument("--scale_radius", type=float, default=None)
    ap.add_argument("--z_start", type=int, default=1)
    ap.add_argument("--z_end", type=int, default=271)
    ap.add_argument("--z_to_slice", choices=("round", "floor", "ceil"), default="round")
    ap.add_argument("--z_offset", type=float, default=1.0)
    ap.add_argument("--tile_w", type=float, default=2720.0)
    ap.add_argument("--tile_h", type=float, default=2720.0)
    args = ap.parse_args()

    translations = load_bigstitcher_translations(args.xml, args.xml_channel)
    scale_radius = args.scale_radius
    if scale_radius is None:
        scale_radius = max(args.scale_x, args.scale_y)
    source_paths = sorted(Path(args.swc_dir).glob(args.pattern))
    slice_paths = sorted(Path(args.slice_dir).glob(args.slice_pattern))

    if not source_paths:
        raise SystemExit("ERROR: no source SWCs found")
    if not slice_paths:
        raise SystemExit("ERROR: no stitched slice SWCs found")

    records = []
    for path in source_paths:
        pos = position_from_path(path)
        if pos is None:
            continue
        tile = pos - args.position_base
        tr = translations.get(tile)
        if tr is None:
            continue
        records.append((path, pos, tile, tr))

    if args.origin == "none":
        origin_x = 0
        origin_y = 0
    else:
        origin_tiles = set(translations) if args.origin == "all_tiles" else {r[2] for r in records}
        origin_x = min(int(math.floor(translations[t][0])) for t in origin_tiles)
        origin_y = min(int(math.floor(translations[t][1])) for t in origin_tiles)

    expected = Counter()
    expected_by_slice = Counter()
    source_bad = 0
    source_nodes = 0
    source_positions = []

    min_canvas_x = 10**18
    min_canvas_y = 10**18
    max_canvas_x = -10**18
    max_canvas_y = -10**18
    for tile, (tx, ty, _) in translations.items():
        x0 = tx - origin_x
        y0 = ty - origin_y
        min_canvas_x = min(min_canvas_x, x0)
        min_canvas_y = min(min_canvas_y, y0)
        max_canvas_x = max(max_canvas_x, x0 + args.tile_w)
        max_canvas_y = max(max_canvas_y, y0 + args.tile_h)

    for path, pos, _tile, (tx, ty, _tz) in records:
        rows, bad = parse_swc(path)
        source_bad += bad
        source_nodes += len(rows)
        source_positions.append(pos)
        if args.placement == "integer":
            dx = int(math.floor(tx - origin_x))
            dy = int(math.floor(ty - origin_y))
        else:
            dx = tx - origin_x
            dy = ty - origin_y
        for row in rows:
            _, node_type, x, y, z, radius, _ = row
            out = (
                0,
                node_type,
                (x * args.scale_x) + dx,
                (y * args.scale_y) + dy,
                z * args.scale_z,
                radius * scale_radius,
                -1,
            )
            slice_num = z_to_slice(out[4], args.z_to_slice, args.z_offset)
            if args.z_start <= slice_num <= args.z_end:
                expected[key(out)] += 1
                expected_by_slice[slice_num] += 1

    actual = Counter()
    actual_by_slice = Counter()
    actual_bad = 0
    actual_nodes = 0
    xs = []
    ys = []
    zs = []
    missing_parents = 0
    duplicate_ids = 0
    empty_slices = 0

    for path in slice_paths:
        slice_num = slice_from_path(path)
        rows, bad = parse_swc(path)
        actual_bad += bad
        actual_nodes += len(rows)
        if not rows:
            empty_slices += 1
        ids = [r[0] for r in rows]
        id_set = set(ids)
        duplicate_ids += len(ids) - len(id_set)
        missing_parents += sum(1 for r in rows if r[6] != -1 and r[6] not in id_set)
        if slice_num is not None:
            actual_by_slice[slice_num] += len(rows)
        for row in rows:
            actual[key(row)] += 1
            xs.append(row[2])
            ys.append(row[3])
            zs.append(row[4])

    missing = expected - actual
    extra = actual - expected
    expected_slice_files = args.z_end - args.z_start + 1
    present_slice_nums = {slice_from_path(p) for p in slice_paths if slice_from_path(p) is not None}
    missing_slice_files = [
        z for z in range(args.z_start, args.z_end + 1)
        if z not in present_slice_nums
    ]
    per_slice_mismatches = [
        z for z in range(args.z_start, args.z_end + 1)
        if expected_by_slice[z] != actual_by_slice[z]
    ]
    out_of_bounds = sum(
        1 for x, y in zip(xs, ys)
        if x < -1e-6 or y < -1e-6 or x > max_canvas_x + 1e-6 or y > max_canvas_y + 1e-6
    )

    print("SOURCE files={} positions={}..{} nodes={} bad_lines={}".format(
        len(source_paths),
        min(source_positions) if source_positions else "n/a",
        max(source_positions) if source_positions else "n/a",
        source_nodes,
        source_bad,
    ))
    print("OUTPUT slice_files={} expected_slice_files={} nodes={} bad_lines={} empty_slices={}".format(
        len(slice_paths), expected_slice_files, actual_nodes, actual_bad, empty_slices
    ))
    print("COORD ranges x={} y={} z={}".format(range_text(xs), range_text(ys), range_text(zs)))
    print("CANVAS approx x=0..{:.3f} y=0..{:.3f} origin=({}, {})".format(
        max_canvas_x, max_canvas_y, origin_x, origin_y
    ))
    print("CHECK total_expected_in_z_range={} total_actual={} match={}".format(
        sum(expected.values()), sum(actual.values()), sum(expected.values()) == sum(actual.values())
    ))
    print("CHECK coordinate_multiset missing={} extra={} match={}".format(
        sum(missing.values()), sum(extra.values()), not missing and not extra
    ))
    print("CHECK per_slice_count_mismatches={} first10={}".format(
        len(per_slice_mismatches), per_slice_mismatches[:10]
    ))
    print("CHECK missing_slice_files={} first10={}".format(
        len(missing_slice_files), missing_slice_files[:10]
    ))
    print("CHECK duplicate_ids={} missing_parents={} out_of_bounds={}".format(
        duplicate_ids, missing_parents, out_of_bounds
    ))

    if missing:
        print("MISSING examples={}".format(list(missing.items())[:3]))
    if extra:
        print("EXTRA examples={}".format(list(extra.items())[:3]))

    failed = (
        source_bad
        or actual_bad
        or missing
        or extra
        or per_slice_mismatches
        or missing_slice_files
        or duplicate_ids
        or missing_parents
        or out_of_bounds
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

