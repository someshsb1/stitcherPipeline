#!/usr/bin/env python3
"""Generate a BigStitcher-compliant dataset XML from a tile config or tile manifest CSV.

Supports:
- tile_config.csv (pixel coords: x, y, z with fov_index or id)
- tile_manifest.csv (physical coords: origin_x_um, origin_y_um, origin_z_um, spacing_*)
"""

from __future__ import print_function
import argparse
import csv
import io
import os
import sys
import xml.etree.ElementTree as ET
from xml.dom import minidom


def parse_csv_stream(path_or_buffer):
    """Read CSV lines, handling MinIO xl.meta inline data or plain CSV file."""
    if isinstance(path_or_buffer, str):
        if not os.path.exists(path_or_buffer):
            raise FileNotFoundError("CSV not found: {}".format(path_or_buffer))
        with open(path_or_buffer, "rb") as f:
            raw = f.read()
    else:
        raw = path_or_buffer.read()

    # If it is MinIO xl.meta, search for CSV header
    for marker in [b",fov_index", b"tile_id,tile_index", b"id,x,y", b"tile,x,y"]:
        idx = raw.find(marker)
        if idx != -1:
            raw = raw[idx:]
            break

    text = raw.decode("utf-8", "replace")
    reader = csv.DictReader(io.StringIO(text))
    return list(reader)


def build_bigstitcher_xml(
    tiles,
    out_path,
    shape_zyx=(201, 2720, 2720),
    spacing_zyx=(0.5, 0.1102, 0.1102),
    channel_index=0,
    timepoints_count=1,
    dataset_name="dataset",
    tile_index_base=0,
):
    """
    Construct SpimData XML with SequenceDescription, ViewSetups, and ViewRegistrations.
    
    Coordinate convention matches stitcher.py:
      pixel translation = (tx, ty, tz)
      affine matrix = [
        [1.0, 0.0, 0.0, tx],
        [0.0, 1.0, 0.0, ty],
        [0.0, 0.0, 1.0, tz]
      ]
    """
    z_size, y_size, x_size = shape_zyx
    z_res, y_res, x_res = spacing_zyx

    spim_data = ET.Element("SpimData", version="0.2")
    base_path = ET.SubElement(spim_data, "BasePath", type="relative")
    base_path.text = "."

    seq_desc = ET.SubElement(spim_data, "SequenceDescription")
    img_loader = ET.SubElement(seq_desc, "ImageLoader", format="bdv.hdf5")
    hdf5 = ET.SubElement(img_loader, "hdf5", type="relative")
    hdf5.text = "{}.h5".format(dataset_name)

    view_setups = ET.SubElement(seq_desc, "ViewSetups")
    view_regs = ET.SubElement(spim_data, "ViewRegistrations")

    for i, t in enumerate(tiles):
        # Determine tile integer ID
        if "fov_index" in t and t["fov_index"] != "":
            tile_num = int(t["fov_index"]) if tile_index_base == 0 else int(t["fov_index"]) + 1
        elif "id" in t and t["id"] != "":
            tile_num = (int(t["id"]) - 1) if tile_index_base == 0 else int(t["id"])
        elif "tile_index_1based" in t and t["tile_index_1based"] != "":
            tile_num = (int(t["tile_index_1based"]) - 1) if tile_index_base == 0 else int(t["tile_index_1based"])
        else:
            tile_num = i if tile_index_base == 0 else (i + 1)

        setup_id = str(i)

        # Determine (tx, ty, tz) in pixels
        if "x" in t and "y" in t:
            tx = float(t["x"])
            ty = float(t["y"])
            tz = float(t.get("z", 0.0))
        elif "origin_x_um" in t and "origin_y_um" in t:
            tx = float(t["origin_x_um"]) / x_res
            ty = float(t["origin_y_um"]) / y_res
            tz = float(t.get("origin_z_um", 0.0)) / z_res
        else:
            raise ValueError("Row {} lacks x,y or origin_x_um,origin_y_um".format(i))

        # ViewSetup element
        vs = ET.SubElement(view_setups, "ViewSetup")
        sid = ET.SubElement(vs, "id")
        sid.text = setup_id
        name = ET.SubElement(vs, "name")
        name.text = "setup {}".format(setup_id)
        size = ET.SubElement(vs, "size")
        size.text = "{} {} {}".format(x_size, y_size, z_size)

        vsize = ET.SubElement(vs, "voxelSize")
        vunit = ET.SubElement(vsize, "unit")
        vunit.text = "um"
        vval = ET.SubElement(vsize, "size")
        vval.text = "{} {} {}".format(x_res, y_res, z_res)

        attrs = ET.SubElement(vs, "attributes")
        for key, val in [
            ("illumination", "0"),
            ("channel", str(channel_index)),
            ("tile", str(tile_num)),
            ("angle", "0"),
        ]:
            attr = ET.SubElement(attrs, key)
            attr.text = val

        # ViewRegistration element
        for tp in range(timepoints_count):
            vr = ET.SubElement(view_regs, "ViewRegistration", timepoint=str(tp), setup=setup_id)

            # 1. Stitching Transform
            vt_stitch = ET.SubElement(vr, "ViewTransform", type="affine")
            nm_stitch = ET.SubElement(vt_stitch, "Name")
            nm_stitch.text = "Stitching Transform"
            af_stitch = ET.SubElement(vt_stitch, "affine")
            af_stitch.text = "1.0 0.0 0.0 {:.6f} 0.0 1.0 0.0 {:.6f} 0.0 0.0 1.0 {:.6f}".format(tx, ty, tz)

            # 2. Translation to Initial Grid (identity since coordinates are absolute stitched offsets)
            vt_grid = ET.SubElement(vr, "ViewTransform", type="affine")
            nm_grid = ET.SubElement(vt_grid, "Name")
            nm_grid.text = "Translation to Initial Grid"
            af_grid = ET.SubElement(vt_grid, "affine")
            af_grid.text = "1.0 0.0 0.0 0.0 0.0 1.0 0.0 0.0 0.0 0.0 1.0 0.0"

    # Timepoints
    tps = ET.SubElement(seq_desc, "Timepoints", type="pattern")
    fmt = ET.SubElement(tps, "integerformat")
    fmt.text = "0"
    first = ET.SubElement(tps, "first")
    first.text = "0"
    last = ET.SubElement(tps, "last")
    last.text = str(max(0, timepoints_count - 1))

    rough_xml = ET.tostring(spim_data, encoding="utf-8")
    reparsed = minidom.parseString(rough_xml)
    pretty = reparsed.toprettyxml(indent="  ", encoding="utf-8")

    out_dir = os.path.dirname(os.path.abspath(out_path))
    if out_dir and not os.path.exists(out_dir):
        os.makedirs(out_dir)

    with open(out_path, "wb") as f:
        f.write(pretty)

    return len(tiles)


def main():
    ap = argparse.ArgumentParser(description="Generate BigStitcher XML from tile coordinate CSV/manifest.")
    ap.add_argument("--csv", required=True, help="Path to tile_config.csv, tile_manifest.csv, or xl.meta")
    ap.add_argument("--out", required=True, help="Output XML path")
    ap.add_argument("--shape_z", type=int, default=201, help="Tile depth in voxels (default: 201)")
    ap.add_argument("--shape_y", type=int, default=2720, help="Tile height in voxels (default: 2720)")
    ap.add_argument("--shape_x", type=int, default=2720, help="Tile width in voxels (default: 2720)")
    ap.add_argument("--spacing_z", type=float, default=0.5, help="Z voxel spacing in um (default: 0.5)")
    ap.add_argument("--spacing_y", type=float, default=0.1102, help="Y voxel spacing in um (default: 0.1102)")
    ap.add_argument("--spacing_x", type=float, default=0.1102, help="X voxel spacing in um (default: 0.1102)")
    ap.add_argument("--channel", type=int, default=0, help="XML channel index (default: 0)")
    ap.add_argument("--tile_index_base", type=int, default=0, choices=[0, 1], help="0 for 0-based tile, 1 for 1-based tile")
    ap.add_argument("--name", default="dataset", help="Dataset name label")
    args = ap.parse_args()

    tiles = parse_csv_stream(args.csv)
    n = build_bigstitcher_xml(
        tiles,
        args.out,
        shape_zyx=(args.shape_z, args.shape_y, args.shape_x),
        spacing_zyx=(args.spacing_z, args.spacing_y, args.spacing_x),
        channel_index=args.channel,
        tile_index_base=args.tile_index_base,
        dataset_name=args.name,
    )
    print("SUCCESS: wrote {} tiles to {}".format(n, args.out))


if __name__ == "__main__":
    main()
