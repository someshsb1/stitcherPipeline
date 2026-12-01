#!/usr/bin/env python3

import sys
from pathlib import Path

import numpy as np


def read_image(path):
    suffix = path.suffix.lower()

    if suffix in (".tif", ".tiff"):
        try:
            import tifffile
            return tifffile.imread(str(path)), "tifffile"
        except Exception as exc:
            raise RuntimeError("Could not read TIFF: {}".format(exc))

    if suffix in (".jp2", ".j2k", ".jpx"):
        errors = []

        try:
            import glymur
            return glymur.Jp2k(str(path))[:], "glymur"
        except Exception as exc:
            errors.append("glymur: {}".format(exc))

        try:
            import imageio
            return imageio.imread(str(path)), "imageio"
        except Exception as exc:
            errors.append("imageio: {}".format(exc))

        try:
            import pyvips

            image = pyvips.Image.new_from_file(
                str(path),
                access="sequential"
            )

            dtype_map = {
                "uchar": np.uint8,
                "char": np.int8,
                "ushort": np.uint16,
                "short": np.int16,
                "uint": np.uint32,
                "int": np.int32,
                "float": np.float32,
                "double": np.float64,
            }

            dtype = dtype_map[image.format]

            array = np.frombuffer(
                image.write_to_memory(),
                dtype=dtype
            ).reshape(image.height, image.width, image.bands)

            if image.bands == 1:
                array = array[:, :, 0]

            return array, "pyvips"

        except Exception as exc:
            errors.append("pyvips: {}".format(exc))

        raise RuntimeError(
            "Could not read JP2:\n  {}".format("\n  ".join(errors))
        )

    raise RuntimeError("Unsupported file extension: {}".format(suffix))


def get_channels(array):
    if array.ndim == 2:
        return [("gray", array)]

    if array.ndim == 3 and array.shape[-1] <= 4:
        return [
            ("channel_{}".format(i), array[:, :, i])
            for i in range(array.shape[-1])
        ]

    if array.ndim == 3 and array.shape[0] <= 4:
        return [
            ("channel_{}".format(i), array[i, :, :])
            for i in range(array.shape[0])
        ]

    return [("entire_array", array)]


def unique_count(array, sample_limit=10000000):
    flat = array.reshape(-1)

    if flat.size <= sample_limit:
        return np.unique(flat).size, "exact"

    indices = np.linspace(
        0,
        flat.size - 1,
        sample_limit,
        dtype=np.int64
    )

    return np.unique(flat[indices]).size, "sampled"


def describe(path):
    array, reader = read_image(path)
    array = np.squeeze(array)

    print("=" * 80)
    print("File:             {}".format(path))
    print("Reader:           {}".format(reader))
    print("File size:        {:.3f} GiB".format(
        path.stat().st_size / float(1024 ** 3)
    ))
    print("Shape:            {}".format(array.shape))
    print("Dimensions:       {}".format(array.ndim))
    print("Data type:        {}".format(array.dtype))
    print("Bits per sample:  {}".format(array.dtype.itemsize * 8))
    print("Total values:     {:,}".format(array.size))

    if array.ndim == 2:
        print("Channel layout:   grayscale, 1 channel")
    elif array.ndim == 3 and array.shape[-1] <= 4:
        print("Channel layout:   {} channels, channel-last".format(
            array.shape[-1]
        ))
    elif array.ndim == 3 and array.shape[0] <= 4:
        print("Channel layout:   {} channels, channel-first".format(
            array.shape[0]
        ))
    else:
        print("Channel layout:   unclear")

    for name, channel in get_channels(array):
        finite = channel[np.isfinite(channel)]

        if finite.size == 0:
            print("\n  {}: no finite values".format(name))
            continue

        count, count_type = unique_count(finite)
        percentiles = np.percentile(
            finite,
            [0, 0.1, 1, 50, 99, 99.9, 100]
        )

        print("\n  {}".format(name))
        print("    min:            {}".format(finite.min()))
        print("    max:            {}".format(finite.max()))
        print("    mean:           {:.6f}".format(finite.mean()))
        print("    nonzero:        {:,}".format(
            np.count_nonzero(finite)
        ))
        print("    unique values:  {:,} ({})".format(
            count,
            count_type
        ))
        print(
            "    percentiles:    "
            "p0={:.3f}, p0.1={:.3f}, p1={:.3f}, "
            "p50={:.3f}, p99={:.3f}, p99.9={:.3f}, "
            "p100={:.3f}".format(*percentiles)
        )

    return array


def main():
    if len(sys.argv) != 3:
        print(
            "Usage: python3 verify_tif_jp2.py FILE1 FILE2",
            file=sys.stderr
        )
        return 1

    paths = [Path(sys.argv[1]), Path(sys.argv[2])]

    for path in paths:
        if not path.is_file():
            print("ERROR: File not found: {}".format(path), file=sys.stderr)
            return 1

    first = describe(paths[0])
    second = describe(paths[1])

    print("\n" + "=" * 80)
    print("COMPARISON")
    print("=" * 80)
    print("Shape match:      {}".format(first.shape == second.shape))
    print("Dtype match:      {}".format(first.dtype == second.dtype))

    if first.ndim >= 2 and second.ndim >= 2:
        print("Height/width match: {}".format(
            first.shape[:2] == second.shape[:2]
        ))

    if first.ndim != second.ndim:
        print(
            "WARNING: The files have different dimensionality/channel layouts."
        )

    if first.dtype != second.dtype:
        print(
            "WARNING: The files have different data types: {} versus {}."
            .format(first.dtype, second.dtype)
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
