"""Writes a UDIF (.dmg) image with zlib (UDZO) or LZMA (ULMO) compressed chunks.

The layout is the same as from ``hdiutil create -layout NONE``: one
block table for the whole disk, zero-fill chunks for all-zero chunks, the XML
property list, and the 512-byte ``koly`` trailer.

``codesign`` signs an image by inserting the signature between the property list and
the trailer, and storing its offset and length in the trailer. :func:`unsigned`
removes it again.
"""

import hashlib
import lzma
import plistlib
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass

SECTOR = 512
CHUNK_SECTORS = 2048

ZERO_FILL = 0x00000000
TERMINATOR = 0xFFFFFFFF
CRC32 = 2

TRAILER_SIZE = 512
CODE_SIGNATURE = 296
"""Offset in the trailer of the code signature's offset and length, written by ``codesign``."""


def checksum(crc: int) -> bytes:
    """:returns: a UDIF checksum field holding a CRC32"""
    return struct.pack(">II", CRC32, 32) + struct.pack(">I", crc).ljust(128, b"\0")


@dataclass(frozen=True)
class Compression:
    """How the chunks of an image are compressed.

    :ivar format: the image format, as named by ``hdiutil``
    :ivar chunk_type: the chunk type in the block table
    :ivar presets: the valid compression presets
    :ivar default_preset: the preset used unless another one is given
    :ivar compress: compresses one chunk with a preset
    """

    format: str
    chunk_type: int
    presets: range
    default_preset: int
    compress: Callable[[bytes, int], bytes]


# Level 6, zlib's default: level 9 makes images 0.25% smaller in 2.5 times the time
UDZO = Compression("UDZO", 0x80000005, range(1, 10), 6, zlib.compress)
ULMO = Compression(
    "ULMO",
    0x80000008,
    range(10),
    # Preset 3 is the last one with the fast match finder: preset 6, which hdiutil uses, makes
    # images 7% smaller in three times the time, and higher presets only add dictionary, which
    # 1 MiB chunks can't use
    3,
    # xz streams without integrity check, since UDIF has its own. Needs macOS 10.15.
    lambda data, preset: lzma.compress(data, format=lzma.FORMAT_XZ, check=lzma.CHECK_NONE, preset=preset),
)
COMPRESSIONS = {compression.format: compression for compression in (UDZO, ULMO)}


def build(
    volume: bytes,
    partition: str,
    compression: Compression = UDZO,
    preset: int | None = None,
    chunk_sectors: int = CHUNK_SECTORS,
) -> bytes:
    """Wraps a volume in a compressed disk image.

    :param volume: the raw volume, a whole number of sectors
    :param partition: the partition type shown by ``hdiutil``, such as ``Apple_HFSX``
    :param compression: how to compress the chunks
    :param preset: the compression preset, by default ``compression.default_preset``
    :param chunk_sectors: the number of sectors per chunk
    :returns: the disk image
    :raises ValueError: for a preset that ``compression`` doesn't have
    """
    preset = compression.default_preset if preset is None else preset
    if preset not in compression.presets:
        first, last = compression.presets.start, compression.presets.stop - 1
        raise ValueError(f"{compression.format} compression presets are {first} to {last}, not {preset}")
    assert len(volume) % SECTOR == 0
    sectors = len(volume) // SECTOR
    data = bytearray()
    chunks = []
    for first in range(0, sectors, chunk_sectors):
        count = min(chunk_sectors, sectors - first)
        raw = volume[first * SECTOR : (first + count) * SECTOR]
        if not any(raw):
            chunks.append(struct.pack(">IIQQQQ", ZERO_FILL, 0, first, count, len(data), 0))
            continue
        compressed = compression.compress(raw, preset)
        chunks.append(struct.pack(">IIQQQQ", compression.chunk_type, 0, first, count, len(data), len(compressed)))
        data += compressed
    chunks.append(struct.pack(">IIQQQQ", TERMINATOR, 0, sectors, 0, len(data), 0))

    volume_crc = zlib.crc32(volume)
    block_table = struct.pack(">4sIQQQII", b"mish", 1, 0, sectors, 0, chunk_sectors, 0xFFFFFFFE)
    block_table += bytes(24) + checksum(volume_crc) + struct.pack(">I", len(chunks)) + b"".join(chunks)

    description = f"whole disk ({partition} : 0)"
    resources = {
        "resource-fork": {
            "blkx": [
                {"Attributes": "0x0050", "CFName": description, "Data": block_table, "ID": "0", "Name": description},
            ],
        },
    }
    xml = plistlib.dumps(resources, fmt=plistlib.FMT_XML, sort_keys=True)

    segment_id = hashlib.sha256(data).digest()[:16]
    trailer = struct.pack(">4sIIIQQQQQII16s", b"koly", 4, 512, 1, 0, 0, len(data), 0, 0, 1, 1, segment_id)
    trailer += struct.pack(">II", 0, 0) + bytes(128)
    trailer += struct.pack(">QQ", len(data), len(xml)) + bytes(120)
    trailer += checksum(zlib.crc32(struct.pack(">I", volume_crc)))
    trailer += struct.pack(">IQ", 2, sectors) + bytes(12)
    assert len(trailer) == TRAILER_SIZE
    return bytes(data) + xml + trailer


def unsigned(image: bytes) -> bytes:
    """Removes the code signature of a disk image.

    :param image: a disk image, signed or not
    :returns: the image as it was before ``codesign`` signed it
    :raises ValueError: if ``image`` isn't a UDIF image
    """
    if len(image) < TRAILER_SIZE or image[-TRAILER_SIZE:][:4] != b"koly":
        raise ValueError("not a UDIF disk image")
    trailer = bytearray(image[-TRAILER_SIZE:])
    offset, length = struct.unpack_from(">QQ", trailer, CODE_SIGNATURE)
    if not length:
        return image
    trailer[CODE_SIGNATURE : CODE_SIGNATURE + 16] = bytes(16)
    return image[:offset] + image[offset + length : -TRAILER_SIZE] + bytes(trailer)
