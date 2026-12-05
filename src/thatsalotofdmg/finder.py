"""Writes the root folder's ``.DS_Store`` and the alias to the background picture.

A ``.DS_Store`` is a B-tree inside a file managed by a buddy allocator. All records
written here fit in one leaf node, so the file has a fixed layout of four blocks,
the same as in files written by Finder: the allocator header, the database header
(``DSDB``), the allocator's root block, and the leaf.
"""

import plistlib
import struct
from dataclasses import dataclass, field
from typing import NamedTuple

from . import hfs

DSDB_ADDRESS = 0x40 | 5
LEAF_ADDRESS = 0x1000 | 12
ROOT_ADDRESS = 0x2000 | 11
"""Block addresses: an offset, aligned to the block size, plus the log2 of the size."""

FREE_BLOCKS = {
    5: [0x20, 0x60], 7: [0x80], 8: [0x100], 9: [0x200], 10: [0x400], 11: [0x800, 0x2800], 12: [0x3000],
    **{log2: [1 << log2] for log2 in range(14, 31)},
}  # fmt: skip
"""The free lists for this layout, by log2 of the block size."""

PAGE_SIZE = 0x1000

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_PER_METER = 1

TIFF_WIDTH = 256
TIFF_HEIGHT = 257
TIFF_X_RESOLUTION = 282
TIFF_RESOLUTION_UNIT = 296
TIFF_PER_CENTIMETER = 3
TIFF_SHORT = 3
TIFF_LONG = 4
TIFF_RATIONAL = 5


@dataclass
class Window:
    """How Finder shows the volume.

    :ivar x: horizontal position of the window on screen
    :ivar y: vertical position of the window on screen
    :ivar width: window width
    :ivar height: window height
    :ivar icon_size: icon size in points
    :ivar text_size: label size in points
    :ivar icons: icon positions by item name
    """

    x: int = 100
    y: int = 100
    width: int = 640
    height: int = 400
    icon_size: int = 128
    text_size: int = 12
    icons: dict[str, tuple[int, int]] = field(default_factory=dict)


class Record(NamedTuple):
    """A ``.DS_Store`` record before encoding.

    :ivar name: the item's name, or "." for the folder itself
    :ivar code: the record's four-character code, such as ``Iloc``
    :ivar kind: the value's type, such as ``blob`` or ``long``
    :ivar value: the value, already encoded for ``kind``
    """

    name: str
    code: bytes
    kind: bytes
    value: bytes

    def encode(self) -> bytes:
        """:returns: the record, with the name in the decomposed form it has on the volume"""
        name = hfs.decomposed(self.name).encode("utf-16-be", "surrogatepass")
        return struct.pack(">I", len(name) // 2) + name + self.code + self.kind + self.value


def png_size(data: bytes) -> tuple[int, int, float]:
    """:returns: width and height in pixels, and the resolution in dpi (72 if not stored)"""
    width, height = struct.unpack_from(">II", data, 16)
    dpi = 72.0
    offset = len(PNG_SIGNATURE)
    while offset + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        if kind == b"pHYs":
            per_unit, _, unit = struct.unpack_from(">IIB", data, offset + 8)
            if unit == PNG_PER_METER:
                dpi = per_unit * 0.0254
        offset += 12 + length
    return width, height, dpi


def tiff_size(data: bytes) -> tuple[int, int, float]:
    """:returns: width and height in pixels of the first image, and its resolution in dpi (72 if not stored)"""
    order = "<" if data[:2] == b"II" else ">"
    (ifd,) = struct.unpack_from(order + "I", data, 4)
    (count,) = struct.unpack_from(order + "H", data, ifd)
    tags: dict[int, float] = {}
    for i in range(count):
        entry = ifd + 2 + 12 * i
        tag, kind, _, value = struct.unpack_from(order + "HHII", data, entry)
        if kind == TIFF_SHORT:
            (tags[tag],) = struct.unpack_from(order + "H", data, entry + 8)
        elif kind == TIFF_LONG:
            tags[tag] = value
        elif kind == TIFF_RATIONAL:
            numerator, denominator = struct.unpack_from(order + "II", data, value)
            tags[tag] = numerator / denominator
    dpi = tags.get(TIFF_X_RESOLUTION, 72.0)
    if tags.get(TIFF_RESOLUTION_UNIT) == TIFF_PER_CENTIMETER:
        dpi *= 2.54
    return int(tags[TIFF_WIDTH]), int(tags[TIFF_HEIGHT]), dpi


def picture_size(data: bytes) -> tuple[int, int]:
    """Reads the size of a PNG picture, or of the first image of a TIFF picture.

    :returns: width and height in points: pixels at 72 dpi, or the resolution stored in the file
    :raises ValueError: for other formats or unreadable files
    """
    try:
        if data.startswith(PNG_SIGNATURE):
            width, height, dpi = png_size(data)
        elif data[:4] in (b"II*\0", b"MM\0*"):
            width, height, dpi = tiff_size(data)
        else:
            raise ValueError("only PNG and TIFF pictures are supported")
    except (struct.error, KeyError) as error:
        raise ValueError(f"unreadable picture: {error!r}") from error
    return round(width * 72 / dpi), round(height * 72 / dpi)


def alias(volume: str, folder: hfs.Entry, item: hfs.Entry) -> bytes:
    """Builds a version 2 alias record for ``item``.

    Alias resolution first looks for a mounted volume with the stored creation date.
    Images built from the same commit have the same dates, so the alias could resolve
    into another image. All dates are 0 instead; resolution then uses the volume name
    and path. The aliases in Apple's own disk images also have dates that match no volume.

    :param volume: volume name
    :param folder: the folder containing ``item``, directly below the root
    :param item: the file the alias points to
    :returns: the alias record
    """

    def pascal(text: str, size: int) -> bytes:
        encoded = text.encode("mac-roman")
        return bytes([len(encoded)]) + encoded.ljust(size - 1, b"\0")

    def unicode(text: str) -> bytes:
        return struct.pack(">H", len(text)) + text.encode("utf-16-be")

    fixed = struct.pack(
        ">4sHHH28sI2sHI64sII4s4shhIH10s",
        bytes(4), 0, 2, 0, pascal(volume, 28), 0, b"H+", 5, folder.cnid,
        pascal(item.name, 64), item.cnid, 0, bytes(4), bytes(4), -1, -1, 0xD02, 0, bytes(10),
    )  # fmt: skip
    tags = [
        (0, folder.name.encode()),
        (1, struct.pack(">I", folder.cnid)),
        (2, f"{volume}:{folder.name}:\0{item.name}".encode()),
        (14, unicode(item.name)),
        (15, unicode(volume)),
        (18, f"/{folder.name}/{item.name}".encode()),
        # Without the mount point, the alias resolves to the folder, not the file
        (19, f"/Volumes/{volume}".encode()),
    ]
    record = fixed
    for tag, value in tags:
        record += struct.pack(">hH", tag, len(value)) + value + b"\0" * (len(value) % 2)
    record += struct.pack(">hH", -1, 0)
    return record[:4] + struct.pack(">H", len(record)) + record[6:]


def blob(data: bytes) -> bytes:
    """:returns: ``data`` encoded as a ``blob`` value"""
    return struct.pack(">I", len(data)) + data


def braces(*items: object) -> str:
    """:returns: ``items`` in the format of ``NSStringFromRect``, such as ``{{0, 0}, {640, 400}}``"""
    return "{" + ", ".join(map(str, items)) + "}"


def bplist(value: dict[str, object]) -> bytes:
    """:returns: ``value`` as a binary property list"""
    return plistlib.dumps(value, fmt=plistlib.FMT_BINARY, sort_keys=True)


def ds_store(window: Window, background: bytes | None) -> bytes:
    """Builds the ``.DS_Store`` of the root folder.

    :param window: the window layout
    :param background: alias to the background picture, if any
    :returns: the file contents
    :raises ValueError: if the records don't fit in one leaf node
    """
    browser: dict[str, object] = {
        "ContainerShowSidebar": False,
        "ShowPathbar": False,
        "ShowSidebar": False,
        "ShowStatusBar": False,
        "ShowTabView": False,
        "ShowToolbar": False,
        "WindowBounds": braces(braces(window.x, window.y), braces(window.width, window.height)),
    }
    icon_view: dict[str, object] = {
        "arrangeBy": "none",
        "backgroundColorBlue": 1.0,
        "backgroundColorGreen": 1.0,
        "backgroundColorRed": 1.0,
        "backgroundType": 0,
        "gridOffsetX": 0.0,
        "gridOffsetY": 0.0,
        "gridSpacing": 100.0,
        "iconSize": float(window.icon_size),
        "labelOnBottom": True,
        "showIconPreview": True,
        "showItemInfo": False,
        "textSize": float(window.text_size),
        "viewOptionsVersion": 1,
    }
    if background is not None:
        icon_view |= {"backgroundType": 2, "backgroundImageAlias": background}

    records = [
        Record(".", b"bwsp", b"blob", blob(bplist(browser))),
        Record(".", b"icvp", b"blob", blob(bplist(icon_view))),
        Record(".", b"vSrn", b"long", struct.pack(">I", 1)),
    ]
    records += [
        Record(name, b"Iloc", b"blob", blob(struct.pack(">II", x, y) + b"\xff" * 8))
        for name, (x, y) in window.icons.items()
    ]
    records.sort(key=lambda r: (hfs.decomposed(r.name).casefold(), r.code))

    leaf = struct.pack(">II", 0, len(records)) + b"".join(r.encode() for r in records)
    if len(leaf) > PAGE_SIZE:
        raise ValueError("too many icon positions for one leaf node")
    database = struct.pack(">5I", 2, 0, len(records), 1, PAGE_SIZE)

    addresses = [ROOT_ADDRESS, DSDB_ADDRESS, LEAF_ADDRESS]
    root = struct.pack(">II", len(addresses), 0) + struct.pack(">256I", *addresses, *[0] * (256 - len(addresses)))
    root += struct.pack(">I", 1) + b"\x04DSDB" + struct.pack(">I", 1)
    for log2 in range(32):
        offsets = FREE_BLOCKS.get(log2, [])
        root += struct.pack(f">I{len(offsets)}I", len(offsets), *offsets)

    # Offsets below are relative to the end of the 4-byte alignment prefix
    body = bytearray(0x2800)
    body[0:16] = struct.pack(">4sIII", b"Bud1", ROOT_ADDRESS & ~31, 0x800, ROOT_ADDRESS & ~31)
    body[16:32] = bytes.fromhex("0000100c000000000000000000000000")
    for address, content in [(DSDB_ADDRESS, database), (LEAF_ADDRESS, leaf), (ROOT_ADDRESS, root)]:
        offset = address & ~31
        body[offset : offset + len(content)] = content
    return struct.pack(">I", 1) + bytes(body)
