"""Helpers for the tests: running the tool, mounting images, and reading back what it wrote."""

import os
import plistlib
import struct
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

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


def ds_store_records(data: bytes) -> list[tuple[str, str, bytes]]:
    """:param data: a ``.DS_Store`` written by :func:`thatsalotofdmg.finder.ds_store`, which has one leaf node
    :returns: the name, code and encoded value of each record"""
    leaf = data[4 + 0x1000 :]
    _, count = struct.unpack_from(">II", leaf)
    records = []
    offset = 8
    for _ in range(count):
        (length,) = struct.unpack_from(">I", leaf, offset)
        offset += 4 + 2 * length
        name = leaf[offset - 2 * length : offset].decode("utf-16-be", "surrogatepass")
        code, kind = leaf[offset : offset + 4].decode(), leaf[offset + 4 : offset + 8]
        offset += 8
        size = struct.unpack_from(">I", leaf, offset)[0] + 4 if kind == b"blob" else 4
        records.append((name, code, leaf[offset : offset + size]))
        offset += size
    return records
