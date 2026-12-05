"""Writes a UDIF (.dmg) image with zlib (UDZO) or LZMA (ULMO) compressed chunks.

The layout is the same as from ``hdiutil create -layout NONE``: one
block table for the whole disk, zero-fill chunks for all-zero chunks, the XML
property list, and the 512-byte ``koly`` trailer.

``codesign`` signs an image by inserting the signature between the property list and
the trailer, and storing its offset and length in the trailer. :func:`unsigned`
removes it again.
"""

import bisect
import hashlib
import plistlib
import struct
import zlib
from collections.abc import Buffer, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import NamedTuple
lazy import lzma

import deflate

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
    :ivar preset: the compression preset; :func:`dataclasses.replace` makes a copy with another one
    :ivar compress: compresses one chunk with a preset
    """

    format: str
    chunk_type: int
    presets: range
    preset: int
    compress: Callable[[Buffer, int], bytes | bytearray]

    def __post_init__(self) -> None:
        """:raises ValueError: for a preset that isn't in ``presets``"""
        if self.preset not in self.presets:
            first, last = self.presets.start, self.presets.stop - 1
            raise ValueError(f"{self.format} compression presets are {first} to {last}, not {self.preset}")


# libdeflate rather than the system's zlib: it's three times as fast, and the same on every platform,
# where a system zlib may be another implementation with different output, such as zlib-ng. Level 9
# makes images 0.4% smaller in 2.3 times the time.
UDZO = Compression("UDZO", 0x80000005, range(1, 13), 6, deflate.zlib_compress)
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


class Volume(NamedTuple):
    """The contents of a disk in pieces, so that they never have to be copied into one buffer.

    :ivar pieces: offsets and contents of everything that isn't zeros, in order and not overlapping
    :ivar size: the size of the disk, a whole number of sectors
    :ivar crc: the CRC32 of the whole disk
    """

    pieces: Sequence[tuple[int, Buffer]]
    size: int
    crc: int

    def read(self, start: int, end: int) -> memoryview | bytearray | None:
        """:returns: the bytes from ``start`` to ``end``: a view if they lie in one piece, a copy if they
        span several, or ``None`` if they're all zeros"""
        overlapping = []
        first = max(bisect.bisect_right(self.pieces, start, key=lambda piece: piece[0]) - 1, 0)
        for offset, data in self.pieces[first:]:
            if offset >= end:
                break
            view = memoryview(data)
            if offset + view.nbytes > start:
                overlapping.append((offset, view))
        if len(overlapping) == 1 and overlapping[0][0] <= start <= end <= overlapping[0][0] + overlapping[0][1].nbytes:
            offset, view = overlapping[0]
            return view[start - offset : end - offset]
        if not overlapping:
            return None
        chunk = bytearray(end - start)
        for offset, view in overlapping:
            low, high = max(offset, start), min(offset + view.nbytes, end)
            chunk[low - start : high - start] = view[low - offset : high - offset]
        return chunk


def build(
    volume: Volume,
    partition: str,
    compression: Compression = UDZO,
    chunk_sectors: int = CHUNK_SECTORS,
) -> bytes:
    """Wraps a volume in a compressed disk image.

    :param volume: the raw volume
    :param partition: the partition type shown by ``hdiutil``, such as ``Apple_HFSX``
    :param compression: how to compress the chunks
    :param chunk_sectors: the number of sectors per chunk
    :returns: the disk image
    """
    assert volume.size % SECTOR == 0
    sectors = volume.size // SECTOR
    ranges = [(first, min(chunk_sectors, sectors - first)) for first in range(0, sectors, chunk_sectors)]

    def compress(first: int, count: int) -> bytes | bytearray:
        raw = volume.read(first * SECTOR, (first + count) * SECTOR)
        return compression.compress(raw, compression.preset) if raw is not None and any(raw) else b""

    # libdeflate and lzma release the GIL, so the chunks are read and compressed in parallel; map keeps them
    # in order. All-zero chunks become zero-fill chunks, with no data.
    with ThreadPoolExecutor() as pool:
        compressed = pool.map(compress, *zip(*ranges, strict=True))
        data = bytearray()
        chunks = []
        for (first, count), chunk in zip(ranges, compressed, strict=True):
            kind = compression.chunk_type if chunk else ZERO_FILL
            chunks.append(struct.pack(">IIQQQQ", kind, 0, first, count, len(data), len(chunk)))
            data += chunk
    chunks.append(struct.pack(">IIQQQQ", TERMINATOR, 0, sectors, 0, len(data), 0))

    block_table = struct.pack(">4sIQQQII", b"mish", 1, 0, sectors, 0, chunk_sectors, 0xFFFFFFFE)
    block_table += bytes(24) + checksum(volume.crc) + struct.pack(">I", len(chunks)) + b"".join(chunks)

    description = f"whole disk ({partition} : 0)"
    resources = {
        "resource-fork": {
            "blkx": [
                {"Attributes": "0x0050", "CFName": description, "Data": block_table, "ID": "0", "Name": description},
            ],
        },
    }
    xml = plistlib.dumps(resources, fmt=plistlib.FMT_XML, sort_keys=True)

    # The block table holds the volume's CRC32 and the size of every chunk, enough to tell images apart
    segment_id = hashlib.sha256(xml).digest()[:16]
    trailer = struct.pack(">4sIIIQQQQQII16s", b"koly", 4, 512, 1, 0, 0, len(data), 0, 0, 1, 1, segment_id)
    trailer += struct.pack(">II", 0, 0) + bytes(128)
    trailer += struct.pack(">QQ", len(data), len(xml)) + bytes(120)
    trailer += checksum(zlib.crc32(struct.pack(">I", volume.crc)))
    trailer += struct.pack(">IQ", 2, sectors) + bytes(12)
    assert len(trailer) == TRAILER_SIZE
    return b"".join((data, xml, trailer))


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
