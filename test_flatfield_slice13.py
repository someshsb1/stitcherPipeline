#!/usr/bin/env python3
"""
test_flatfield_slice13.py: Test flat-field shading correction and tile gain balancing
directly on Slice 13 to eliminate the square tile grid artifacts.
"""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import scipy.ndimage as ndi
from PIL import Image
from scipy.sparse import lil_matrix
from scipy.sparse.linalg import lsqr

sys.path.insert(0, "/home/someshbalani/somesh/stitchingPipeline")
from bigstitcher_xml import load_bigstitcher_translations
from stitch_barcodes import compute_mosaic_bounds
from zarr_reader import read_zarr_slice


def main():
    t0 = time.time()
    xml_path = "/home/someshbalani/somesh/stitchingPipeline/202608-mouse-1k-barcode-1k-gene_FP.xml"
    tile_trans = load_bigstitcher_translations(xml_path, 0)
    tile_crop = (56, 2720, 0, 2492)
    cy0, cy1, cx0, cx1 = tile_crop
    th, tw = cy1 - cy0, cx1 - cx0
    min_x, min_y = compute_mosaic_bounds(tile_trans, tile_crop)

    # 1. Load and upsample flat-field profile
    ff_path = "/home/someshbalani/somesh/stitchingPipeline/flatfield_profile_4x.npy"
    ff_4x = np.load(ff_path)
    ff_full = ndi.zoom(ff_4x, (th / ff_4x.shape[0], tw / ff_4x.shape[1]), order=1).astype(np.float32)
    ff_full = np.clip(ff_full, 0.4, 2.0)
    print("Flat-field profile shape: {}".format(ff_full.shape))

    # 2. Read tiles in parallel (16 threads) or load cache
    z_slice = 13
    page0 = z_slice - 1
    zarr_root = "/mnt/nfs/main/M38/main/minio/data/um1-data/202608-mouse-1k-barcode-1k-gene/fp_tiles"
    cache_path = "/tmp/slice13_raw_tiles_ds2.npz"

    tile_ids = sorted(tile_trans.keys())
    raw_tiles = {}

    if os.path.exists(cache_path):
        print("Loading cached downsampled raw tiles from {}...".format(cache_path))
        with np.load(cache_path) as data:
            for k in data.files:
                raw_tiles[int(k)] = data[k]
        print("Loaded {} cached tiles in {:.2f}s".format(len(raw_tiles), time.time() - t0))
    else:
        print("Reading {} tiles for slice 13 in parallel from NFS...".format(len(tile_ids)))

        def load_tile(t_id):
            pos_num = t_id + 1
            zpath = os.path.join(zarr_root, "Position{:03d}.zarr".format(pos_num))
            try:
                raw = read_zarr_slice(zpath, page0)
                cropped = raw[cy0:cy1, cx0:cx1]
                # store at 2x downsampling for ultra-fast experimentation
                return t_id, cropped[::2, ::2]
            except Exception as e:
                return t_id, None

        with ThreadPoolExecutor(max_workers=16) as pool:
            loaded = pool.map(load_tile, tile_ids)

        for t_id, arr in loaded:
            if arr is not None:
                raw_tiles[t_id] = arr
        print("Saving tile cache to {}...".format(cache_path))
        np.savez_compressed(cache_path, **{str(k): v for k, v in raw_tiles.items()})
        print("Loaded and cached {} tiles in {:.2f}s".format(len(raw_tiles), time.time() - t0))

    # Apply 2D flat-field profile (downsampled to match raw_tiles ds=2)
    ff_sub = ff_full[::2, ::2]
    tiles = {t_id: arr.astype(np.float32) / ff_sub for t_id, arr in raw_tiles.items()}

    # 3. Inter-tile gain balancing
    tile_keys = sorted(tiles.keys())
    key_to_idx = {k: i for i, k in enumerate(tile_keys)}
    n_tiles = len(tile_keys)

    overlap_pairs = []
    for i, t1 in enumerate(tile_keys):
        tx1, ty1, _ = tile_trans[t1]
        x1_min, y1_min = tx1 + cx0, ty1 + cy0
        x1_max, y1_max = x1_min + tw, y1_min + th

        for j in range(i + 1, n_tiles):
            t2 = tile_keys[j]
            tx2, ty2, _ = tile_trans[t2]
            x2_min, y2_min = tx2 + cx0, ty2 + cy0
            x2_max, y2_max = x2_min + tw, y2_min + th

            ix_min = max(x1_min, x2_min)
            ix_max = min(x1_max, x2_max)
            iy_min = max(y1_min, y2_min)
            iy_max = min(y1_max, y2_max)

            # In ds=2 coordinates:
            if (ix_max - ix_min) > 40 and (iy_max - iy_min) > 40:
                y1_rel0 = int(round((iy_min - y1_min) / 2))
                y1_rel1 = int(round((iy_max - y1_min) / 2))
                x1_rel0 = int(round((ix_min - x1_min) / 2))
                x1_rel1 = int(round((ix_max - x1_min) / 2))

                y2_rel0 = int(round((iy_min - y2_min) / 2))
                y2_rel1 = int(round((iy_max - y2_min) / 2))
                x2_rel0 = int(round((ix_min - x2_min) / 2))
                x2_rel1 = int(round((ix_max - x2_min) / 2))

                sub1 = tiles[t1][y1_rel0:y1_rel1:2, x1_rel0:x1_rel1:2]
                sub2 = tiles[t2][y2_rel0:y2_rel1:2, x2_rel0:x2_rel1:2]

                mh = min(sub1.shape[0], sub2.shape[0])
                mw = min(sub1.shape[1], sub2.shape[1])
                if mh > 5 and mw > 5:
                    s1 = sub1[:mh, :mw]
                    s2 = sub2[:mh, :mw]
                    # Focus on real tissue signal
                    mask = (s1 > 80) & (s2 > 80)
                    if np.sum(mask) > 150:
                        med1 = np.median(s1[mask])
                        med2 = np.median(s2[mask])
                        if med1 > 40 and med2 > 40:
                            log_diff = float(np.log(med1) - np.log(med2))
                            overlap_pairs.append((i, j, log_diff))

    print("Found {} valid overlapping tile pairs with strong tissue signal.".format(len(overlap_pairs)))

    if overlap_pairs:
        A = lil_matrix((len(overlap_pairs) + 1, n_tiles), dtype=np.float32)
        b = np.zeros(len(overlap_pairs) + 1, dtype=np.float32)

        for row_idx, (i, j, log_diff) in enumerate(overlap_pairs):
            A[row_idx, i] = 1.0
            A[row_idx, j] = -1.0
            b[row_idx] = log_diff

        A[-1, :] = 1.0 / n_tiles
        b[-1] = 0.0

        # Use L2 damping to avoid extreme drifts for fringe tiles
        res = lsqr(A.tocsr(), b, damp=2.0)
        log_gains = res[0]
        tile_gains = np.exp(-log_gains)
        tile_gains /= np.median(tile_gains)
        # Clamp gains to safe optical range [0.85, 1.18]
        tile_gains = np.clip(tile_gains, 0.85, 1.18)
        print("Tile gains min: {:.3f}, max: {:.3f}, std: {:.3f}".format(
            tile_gains.min(), tile_gains.max(), tile_gains.std()
        ))
    else:
        tile_gains = np.ones(n_tiles, dtype=np.float32)

    gain_dict = {t: tile_gains[i] for i, t in enumerate(tile_keys)}

    # 4. Cosine feathering weights (160 px wide)
    feather_px = 160
    wx = np.ones(tw, dtype=np.float32)
    wy = np.ones(th, dtype=np.float32)
    rx = 0.5 * (1.0 - np.cos(np.linspace(0, np.pi, feather_px)))
    ry = 0.5 * (1.0 - np.cos(np.linspace(0, np.pi, feather_px)))
    wx[:feather_px] = rx
    wx[-feather_px:] = rx[::-1]
    wy[:feather_px] = ry
    wy[-feather_px:] = ry[::-1]
    w_2d = np.outer(wy, wx)

    # 5. Render canvases at 16x downsampling (step=8 relative to ds=2 tiles)
    ds = 16
    step = ds // 2
    out_W = int(44404 // ds) + 10
    out_H = int(51611 // ds) + 10
    w_ds = w_2d[::ds, ::ds]

    def render_slice(tile_source, use_gain=True, blend_mode="blend"):
        canvas_acc = np.zeros((out_H, out_W), dtype=np.float32)
        canvas_w = np.zeros((out_H, out_W), dtype=np.float32)
        canvas_max = np.zeros((out_H, out_W), dtype=np.float32)

        for t in tile_keys:
            tx, ty, _ = tile_trans[t]
            x0 = int(round((tx + cx0 - min_x) / ds))
            y0 = int(round((ty + cy0 - min_y) / ds))

            g = gain_dict[t] if use_gain else 1.0
            tile_data = tile_source[t][::step, ::step].astype(np.float32) * g
            h_sub, w_sub = tile_data.shape
            w_sub_eff = w_ds[:h_sub, :w_sub] * (tile_data > 0)

            if blend_mode == "max":
                canvas_max[y0:y0 + h_sub, x0:x0 + w_sub] = np.maximum(
                    canvas_max[y0:y0 + h_sub, x0:x0 + w_sub], tile_data
                )
            else:
                canvas_acc[y0:y0 + h_sub, x0:x0 + w_sub] += tile_data * w_sub_eff
                canvas_w[y0:y0 + h_sub, x0:x0 + w_sub] += w_sub_eff

        if blend_mode == "max":
            return canvas_max
        nz = canvas_w > 0
        res = np.zeros_like(canvas_acc)
        res[nz] = canvas_acc[nz] / canvas_w[nz]
        return res

    print("Rendering raw stitch (original max blend)...")
    raw_img = render_slice(raw_tiles, use_gain=False, blend_mode="max")

    print("Rendering Flat-Field Only (160px cosine blend)...")
    ff_only_img = render_slice(tiles, use_gain=False, blend_mode="blend")

    print("Rendering Flat-Field + Gain-Balanced (160px cosine blend)...")
    ff_gain_img = render_slice(tiles, use_gain=True, blend_mode="blend")

    # Save images with identical percentile scaling
    pos_res = ff_gain_img[ff_gain_img > 0]
    p1, p99 = np.percentile(pos_res, [1.0, 99.2])
    print("Normalizing with p1={:.1f}, p99={:.1f}".format(p1, p99))

    def save_png(arr, path):
        clipped = np.clip((arr - p1) / (p99 - p1) * 255.0, 0, 255).astype(np.uint8)
        Image.fromarray(clipped).save(path)
        print("Saved: {}".format(path))

    art_dir = "/home/someshbalani/.gemini/antigravity/brain/d24637a9-2343-4855-8468-9138d068cf69"
    save_png(raw_img, os.path.join(art_dir, "slice13_comparison_raw.png"))
    save_png(ff_only_img, os.path.join(art_dir, "slice13_comparison_flatfield_only.png"))
    save_png(ff_gain_img, os.path.join(art_dir, "slice13_flatfield_gainbalanced.png"))

    print("ALL DONE in {:.2f}s!".format(time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
