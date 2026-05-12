#!/usr/bin/env python3
"""Shared BigStitcher XML transform parsing helpers."""

import xml.etree.ElementTree as ET


def local_name(tag):
    return tag.split("}", 1)[-1] if "}" in tag else tag


def find_first(elem, name):
    for e in elem.iter():
        if local_name(e.tag) == name:
            return e
    return None


def find_all(elem, name):
    return [e for e in elem.iter() if local_name(e.tag) == name]


def parse_affine_3x4(text):
    nums = [float(x) for x in (text or "").strip().split()]
    if len(nums) != 12:
        raise ValueError("Expected 12 affine values, got {}".format(len(nums)))
    return [
        nums[0:4],
        nums[4:8],
        nums[8:12],
        [0.0, 0.0, 0.0, 1.0],
    ]


def get_attr_from_viewsetup(vs, key):
    key = key.lower()
    for ch in list(vs):
        if local_name(ch.tag).lower() in ("attributes", "attribute"):
            for g in list(ch):
                if local_name(g.tag).lower() == key:
                    txt = (g.text or "").strip()
                    if not txt:
                        return None
                    return int(float(txt))
    return None


def load_bigstitcher_translations(xml_path, xml_channel):
    """Return tile -> (tx, ty, tz) using Stitching Transform + grid transform."""
    tree = ET.parse(str(xml_path))
    root = tree.getroot()

    seq = find_first(root, "SequenceDescription")
    view_setups = find_first(seq, "ViewSetups") if seq is not None else None
    if view_setups is None:
        raise RuntimeError("XML missing SequenceDescription/ViewSetups")

    tile_to_setup = {}
    for vs in find_all(view_setups, "ViewSetup"):
        sid = find_first(vs, "id")
        if sid is None or not sid.text:
            continue
        tile = get_attr_from_viewsetup(vs, "tile")
        channel = get_attr_from_viewsetup(vs, "channel")
        if tile is None or channel is None:
            continue
        if int(channel) == xml_channel:
            tile_to_setup[int(tile)] = sid.text.strip()

    regs = find_first(root, "ViewRegistrations")
    if regs is None:
        raise RuntimeError("XML missing ViewRegistrations")

    setup_to_transforms = {}
    for vr in find_all(regs, "ViewRegistration"):
        setup = (vr.attrib.get("setup") or "").strip()
        if not setup:
            setup_el = find_first(vr, "setup") or find_first(vr, "setupAttribute")
            if setup_el is not None and setup_el.text:
                setup = setup_el.text.strip()
        if not setup:
            continue

        transforms = {}
        for vt in find_all(vr, "ViewTransform"):
            name_el = find_first(vt, "Name")
            affine_el = find_first(vt, "affine")
            if name_el is None or affine_el is None or not name_el.text or not affine_el.text:
                continue
            transforms[name_el.text.strip()] = parse_affine_3x4(affine_el.text)
        if transforms:
            setup_to_transforms[setup] = transforms

    identity = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    tile_to_translation = {}
    for tile, setup in tile_to_setup.items():
        transforms = setup_to_transforms.get(setup, {})
        stitch = transforms.get("Stitching Transform")
        if stitch is None:
            continue
        grid = (
            transforms.get("Translation to Initial Grid")
            or transforms.get("Translation to Regular Grid")
            or identity
        )
        tile_to_translation[tile] = (
            stitch[0][3] + grid[0][3],
            stitch[1][3] + grid[1][3],
            stitch[2][3] + grid[2][3],
        )

    if not tile_to_translation:
        raise RuntimeError("No usable tile translations found for XML channel {}".format(xml_channel))

    return tile_to_translation
