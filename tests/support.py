"""Helpers for the tests: running the tool, mounting images, and reading back what it wrote."""

import ctypes
import io
import os
import plistlib
import struct
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from ds_store import DSStore

from thatsalotofdmg import hfs

macos = pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS tools")

USAGE_ERROR = 2
"""Exit status of argparse for invalid arguments."""


def run_cli(*args: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Runs ``python -m thatsalotofdmg``. ``SOURCE_DATE_EPOCH`` is 0 unless ``env`` sets or omits it."""
    environment = {k: v for k, v in os.environ.items() if k != "SOURCE_DATE_EPOCH"}
    environment |= {"SOURCE_DATE_EPOCH": "0"} if env is None else env
    command = [sys.executable, "-m", "thatsalotofdmg", *map(str, args)]
    return subprocess.run(command, capture_output=True, text=True, env=environment, check=False)


@contextmanager
def mount(image: Path) -> Iterator[Path]:
    """Mounts ``image`` read-only and hidden from Finder, under ``/Volumes``.

    :returns: the mount point
    """
    attach = subprocess.run(
        ["hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen", "-plist", image], capture_output=True, check=True
    )
    entities = plistlib.loads(attach.stdout)["system-entities"]
    mountpoint = Path(next(entity["mount-point"] for entity in entities if "mount-point" in entity))
    try:
        yield mountpoint
    finally:
        subprocess.run(["hdiutil", "detach", "-quiet", mountpoint], check=True)


def fsck(image: Path) -> str:
    """:returns: the output of a read-only ``fsck_hfs`` of the image"""
    attach = subprocess.run(
        ["hdiutil", "attach", "-nomount", "-noverify", "-readonly", image], check=True, capture_output=True, text=True
    )
    device = attach.stdout.split()[0]
    try:
        return subprocess.run(["fsck_hfs", "-n", device], capture_output=True, text=True, check=False).stdout
    finally:
        subprocess.run(["hdiutil", "detach", "-quiet", device], check=True)


if sys.platform == "darwin":
    libc = ctypes.CDLL(None, use_errno=True)
    XATTR_NOFOLLOW = 0x0001

    def set_attribute(path: Path, name: str, value: bytes) -> None:
        """Sets the extended attribute ``name`` of ``path`` itself, not of a symlink's target"""
        if libc.setxattr(os.fsencode(path), os.fsencode(name), value, len(value), 0, XATTR_NOFOLLOW) < 0:
            errno = ctypes.get_errno()
            raise OSError(errno, os.strerror(errno), str(path))

else:

    def set_attribute(path: Path, name: str, value: bytes) -> None:
        """Sets the extended attribute ``name`` of ``path`` itself, in the user namespace"""
        os.setxattr(path, "user." + name, value, follow_symlinks=False)


def root_names(volume: bytes) -> list[str]:
    """:param volume: a raw HFS+ or HFSX volume
    :returns: the on-disk names of the entries in the root folder, in catalog order"""
    header = volume[hfs.VOLUME_HEADER_OFFSET : hfs.VOLUME_HEADER_OFFSET + hfs.VOLUME_HEADER_SIZE]
    (block_size,) = struct.unpack_from(">I", header, 40)
    (catalog_start,) = struct.unpack_from(">I", header, 112 + 80 * 2 + 16)
    catalog = volume[catalog_start * block_size :]
    (first_leaf,) = struct.unpack_from(">I", catalog, 14 + 10)
    (node_size,) = struct.unpack_from(">H", catalog, 14 + 18)
    names = []
    node = first_leaf
    while node:
        data = catalog[node * node_size : (node + 1) * node_size]
        (flink,) = struct.unpack_from(">I", data)
        (count,) = struct.unpack_from(">H", data, 10)
        for offset in reversed(struct.unpack_from(f">{count}H", data, node_size - 2 * count)):
            key_length, parent, length = struct.unpack_from(">HIH", data, offset)
            (kind,) = struct.unpack_from(">h", data, offset + 2 + key_length)
            if parent == hfs.ROOT_ID and kind in (hfs.RecordType.FOLDER, hfs.RecordType.FILE):
                names.append(data[offset + 8 : offset + 8 + 2 * length].decode("utf-16-be", "surrogatepass"))
        node = flink
    return names


def ds_store_records(data: bytes) -> list[tuple[str, str, object]]:
    """Reads a ``.DS_Store`` with the ``ds_store`` package, which shares no code with ours.

    :returns: the name, code and decoded value of each record, in B-tree order
    """
    with DSStore.open(io.BytesIO(data), "r") as store:
        return [(entry.filename, entry.code.decode(), entry.value) for entry in store]


def ds_store_blocks(data: bytes) -> tuple[list[int], list[list[int]]]:
    """Reads the buddy allocator of a ``.DS_Store``.

    :returns: the block addresses, by number, and the offsets of the free blocks, by log2 of their size
    """
    body = data[4:]
    magic, root_offset, root_size, root_again = struct.unpack_from(">4sIII", body)
    assert magic == b"Bud1"
    assert root_offset == root_again
    root = body[root_offset : root_offset + root_size]
    count = struct.unpack_from(">I", root)[0]
    addresses = list(struct.unpack_from(f">{count}I", root, 8))
    position = 8 + 4 * (-(-count // 256) * 256)
    toc_entries = struct.unpack_from(">I", root, position)[0]
    position += 4
    for _ in range(toc_entries):
        position += 1 + root[position] + 4
    free = []
    for _ in range(32):
        length = struct.unpack_from(">I", root, position)[0]
        free.append(list(struct.unpack_from(f">{length}I", root, position + 4)))
        position += 4 + 4 * length
    return addresses, free
