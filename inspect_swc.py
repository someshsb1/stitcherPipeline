#!/usr/bin/env python3
"""Summarize SWC structure for a few files before stitching."""

import argparse
import math
import re
from pathlib import Path


POS_RE = re.compile(r"Position(\d+)", re.IGNORECASE)


def parse_swc(path):
    comments = 0
    blank = 0
    nodes = []
    bad_lines = []
    extra_cols = {}

    with open(path, "r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            stripped = line.strip()
            if not stripped:
                blank += 1
                continue
            if stripped.startswith("#"):
                comments += 1
                continue
            parts = stripped.split()
            if len(parts) < 7:
                bad_lines.append((lineno, "too few columns", stripped[:120]))
                continue
            extra_cols[len(parts)] = extra_cols.get(len(parts), 0) + 1
            try:
                node_id = int(float(parts[0]))
                node_type = int(float(parts[1]))
                x = float(parts[2])
                y = float(parts[3])
                z = float(parts[4])
                radius = float(parts[5])
                parent = int(float(parts[6]))
            except ValueError as exc:
                bad_lines.append((lineno, str(exc), stripped[:120]))
                continue
            nodes.append((node_id, node_type, x, y, z, radius, parent))

    return comments, blank, nodes, bad_lines, extra_cols


def range_text(values):
    if not values:
        return "n/a"
    return "{}..{}".format(min(values), max(values))


def fmt_float(value):
    if value is None:
        return "n/a"
    if math.isclose(value, round(value)):
        return str(int(round(value)))
    return "{:.4f}".format(value)


def summarize(path):
    comments, blank, nodes, bad_lines, extra_cols = parse_swc(path)
    ids = [n[0] for n in nodes]
    types = sorted(set(n[1] for n in nodes))
    xs = [n[2] for n in nodes]
    ys = [n[3] for n in nodes]
    zs = [n[4] for n in nodes]
    radii = [n[5] for n in nodes]
    parents = [n[6] for n in nodes]
    id_set = set(ids)
    missing_parents = sorted(set(p for p in parents if p != -1 and p not in id_set))
    roots = sum(1 for p in parents if p == -1)
    duplicate_ids = len(ids) - len(id_set)
    pos_match = POS_RE.search(path.name)
    pos = int(pos_match.group(1)) if pos_match else None

    print("FILE {}".format(path))
    print("  position={} xml_tile_if_base1={}".format(pos if pos is not None else "n/a", pos - 1 if pos is not None else "n/a"))
    print("  comments={} blank={} nodes={} bad_lines={}".format(comments, blank, len(nodes), len(bad_lines)))
    print("  columns={}".format(dict(sorted(extra_cols.items()))))
    print("  ids={} duplicate_ids={} roots={} missing_parent_count={}".format(
        range_text(ids), duplicate_ids, roots, len(missing_parents)
    ))
    print("  types={}".format(types))
    print("  x={} y={} z={} radius={}".format(
        "{}..{}".format(fmt_float(min(xs)) if xs else "n/a", fmt_float(max(xs)) if xs else "n/a"),
        "{}..{}".format(fmt_float(min(ys)) if ys else "n/a", fmt_float(max(ys)) if ys else "n/a"),
        "{}..{}".format(fmt_float(min(zs)) if zs else "n/a", fmt_float(max(zs)) if zs else "n/a"),
        "{}..{}".format(fmt_float(min(radii)) if radii else "n/a", fmt_float(max(radii)) if radii else "n/a"),
    ))
    if missing_parents:
        print("  missing_parents_first10={}".format(missing_parents[:10]))
    if bad_lines:
        print("  bad_lines_first3={}".format(bad_lines[:3]))


def main():
    ap = argparse.ArgumentParser(description="Inspect a few SWC files for structure/ranges.")
    ap.add_argument("paths", nargs="*", help="Specific SWC files to inspect")
    ap.add_argument("--dir", default="", help="Directory to sample from")
    ap.add_argument("--pattern", default="Position*_scaled.swc")
    ap.add_argument("--limit", type=int, default=5)
    args = ap.parse_args()

    paths = [Path(p) for p in args.paths]
    if args.dir:
        sampled = sorted(Path(args.dir).glob(args.pattern))[:args.limit]
        paths.extend(sampled)
    if not paths:
        ap.error("provide SWC paths or --dir")

    for idx, path in enumerate(paths):
        if idx:
            print()
        summarize(path)


if __name__ == "__main__":
    main()
