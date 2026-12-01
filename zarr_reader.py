#!/usr/bin/env python3
"""High-performance reader for Zarr v3 tiles stored either as standard directories
or within MinIO on-disk backend storage (xl.meta + part.1 blocks).

Supports random-access slicing of 3D image arrays without full dataset decompression.
"""

from __future__ import print_function
import os
import io
import asyncio
import numpy as np

try:
    import zarr
    from zarr.storage import LocalStore
    from zarr.core.buffer import default_buffer_prototype
    from zarr.storage._local import RangeByteRequest, OffsetByteRequest, SuffixByteRequest
    HAS_ZARR_V3 = True
except Exception:
    HAS_ZARR_V3 = False


class MinioPartReader(io.RawIOBase):
    """Seekable stream that strips MinIO HighwayHash/CRC checksum headers (default 32 bytes per 1MB block)."""

    def __init__(self, path, block_size=1048576, csum_size=32):
        self.f = open(path, "rb")
        self.block_size = block_size
        self.csum_size = csum_size
        self.phys_block = block_size + csum_size
        self.pos = 0

        self.f.seek(0, 2)
        phys_len = self.f.tell()
        nblocks = phys_len // self.phys_block
        rem = phys_len % self.phys_block
        self.logical_size = nblocks * block_size + max(0, rem - csum_size)

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        if whence == 0:
            self.pos = offset
        elif whence == 1:
            self.pos += offset
        elif whence == 2:
            self.pos = self.logical_size + offset
        self.pos = max(0, min(self.pos, self.logical_size))
        return self.pos

    def readinto(self, b):
        if self.pos >= self.logical_size:
            return 0
        to_read = min(len(b), self.logical_size - self.pos)
        bytes_read = 0
        while bytes_read < to_read:
            cur_logical = self.pos + bytes_read
            b_idx = cur_logical // self.block_size
            b_off = cur_logical % self.block_size
            phys_pos = b_idx * self.phys_block + self.csum_size + b_off
            self.f.seek(phys_pos)
            chunk_wanted = min(to_read - bytes_read, self.block_size - b_off)
            data = self.f.read(chunk_wanted)
            if not data:
                break
            b[bytes_read : bytes_read + len(data)] = data
            bytes_read += len(data)
        self.pos += bytes_read
        return bytes_read

    def close(self):
        if hasattr(self, "f") and self.f is not None:
            self.f.close()
            self.f = None
        super().close()


if HAS_ZARR_V3:

    class MinioBackendZarrStore(LocalStore):
        """Zarr v3 LocalStore adapter for MinIO on-disk backend layout."""

        def _resolve(self, key):
            target = os.path.join(str(self.root), key)
            if os.path.isfile(target):
                return "file", target
            xl = os.path.join(target, "xl.meta")
            if os.path.exists(xl):
                for ent in os.listdir(target):
                    if ent != "xl.meta":
                        p = os.path.join(target, ent, "part.1")
                        if os.path.exists(p):
                            return "part", p
                return "xl_inline", xl
            return None, None

        async def get(self, key, prototype=None, byte_range=None):
            if prototype is None:
                prototype = default_buffer_prototype()
            kind, path = self._resolve(key)
            if kind is None:
                return None

            if kind == "xl_inline":
                with open(path, "rb") as f:
                    raw = f.read()
                idx = raw.find(b'{\n  "')
                if idx == -1:
                    idx = raw.find(b'{"')
                if idx == -1:
                    return None
                data = raw[idx:]
                if byte_range is not None:
                    f_mem = io.BytesIO(data)
                    return self._apply_byte_range(f_mem, prototype, byte_range, len(data))
                return prototype.buffer.from_bytes(data)

            if kind == "file":
                f = open(path, "rb")
                size = os.path.getsize(path)
            else:  # 'part'
                f = MinioPartReader(path)
                size = f.logical_size

            try:
                return self._apply_byte_range(f, prototype, byte_range, size)
            finally:
                f.close()

        def _apply_byte_range(self, f, prototype, byte_range, size):
            if byte_range is None:
                f.seek(0)
                return prototype.buffer.from_bytes(f.read())
            if isinstance(byte_range, RangeByteRequest):
                f.seek(byte_range.start)
                return prototype.buffer.from_bytes(f.read(byte_range.end - f.tell()))
            elif isinstance(byte_range, OffsetByteRequest):
                f.seek(byte_range.offset)
            elif isinstance(byte_range, SuffixByteRequest):
                f.seek(max(0, size - byte_range.suffix))
            else:
                raise TypeError("Unexpected byte_range: {}".format(byte_range))
            return prototype.buffer.from_bytes(f.read())

        async def exists(self, key):
            kind, _ = self._resolve(key)
            return kind is not None


def open_zarr_tile(zarr_path):
    """Open a Zarr store whether it is a normal directory or MinIO backend directory."""
    if not HAS_ZARR_V3:
        raise RuntimeError("Zarr v3 is required to open Zarr tiles. Install with pip install zarr.")
    zarr_path = os.path.abspath(zarr_path)
    xl_test = os.path.join(zarr_path, "zarr.json", "xl.meta")
    if os.path.exists(xl_test):
        store = MinioBackendZarrStore(root=zarr_path)
    else:
        store = zarr_path
    return zarr.open(store=store, mode="r")


def read_zarr_slice(zarr_path, z_slice_0based, array_name="image"):
    """
    Extract a single 2D slice from a 3D Zarr array.
    Returns 2D uint16 numpy array of shape (H, W).
    """
    g = open_zarr_tile(zarr_path)
    arr = g[array_name]
    slice_2d = arr[int(z_slice_0based), :, :]
    return np.asarray(slice_2d, dtype=np.uint16)


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 3:
        print("Usage: {} <path_to.zarr> <z_slice_0based>".format(sys.argv[0]))
        sys.exit(1)
    tile_path = sys.argv[1]
    z_idx = int(sys.argv[2])
    sl = read_zarr_slice(tile_path, z_idx)
    print("Read slice z={} from {}: shape={}, dtype={}, min={}, max={}, mean={:.2f}".format(
        z_idx, tile_path, sl.shape, sl.dtype, sl.min(), sl.max(), float(sl.mean())
    ))
