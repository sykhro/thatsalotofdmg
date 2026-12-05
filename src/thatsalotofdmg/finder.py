"""Writes the root folder's ``.DS_Store`` and the alias to the background picture.

A ``.DS_Store`` is a B-tree inside a file managed by a buddy allocator. The allocator
splits a 2 GiB address space into blocks whose sizes are powers of two, starting
with a 32-byte header at offset 0. Its root block lists the address of every
other block, by number, and the free blocks of each size. Block 1 is the
database header (``DSDB``), which points at the root node of the B-tree.

The B-tree is a classic one, not a B+ tree: index nodes hold records too, each
one between the children with the records before and after it.
"""

import bisect
import copy
import plistlib
import struct
from dataclasses import dataclass, field
from typing import NamedTuple

from . import hfs

ADDRESS_BITS = 31
HEADER_SIZE = 32
"""Also the smallest block."""
SIZE_MASK = HEADER_SIZE - 1
"""Blocks are aligned to at least 32 bytes, so a block address keeps the log2 of the size in the low bits."""
ADDRESSES_PER_PAGE = 256
"""The root block lists block addresses in groups of this many."""
FIRST_NODE = 2
"""Block 0 is the allocator's root block, block 1 the database header."""

PAGE_SIZE = 0x1000
NODE_HEADER_SIZE = 8
CHILD_SIZE = 4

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


def png_size(data: hfs.Contents) -> tuple[int, int, float]:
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


def tiff_size(data: hfs.Contents) -> tuple[int, int, float]:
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


def picture_size(data: hfs.Contents) -> tuple[int, int]:
    """Reads the size of a PNG picture, or of the first image of a TIFF picture.

    :returns: width and height in points: pixels at 72 dpi, or the resolution stored in the file
    :raises ValueError: for other formats or unreadable files
    """
    try:
        if data[: len(PNG_SIGNATURE)] == PNG_SIGNATURE:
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


class Allocator:
    """A buddy allocator that hands out the lowest free block that fits.

    :ivar free: the offsets of the free blocks, by log2 of their size, in ascending order
    :ivar end: the end of the last allocated block
    """

    def __init__(self) -> None:
        self.free: list[list[int]] = [[] for _ in range(ADDRESS_BITS)] + [[0]]
        self.end = 0

    def allocate(self, size: int) -> int:
        """:returns: the address of a block of at least ``size`` bytes: its offset plus the log2 of its size"""
        log2 = max(HEADER_SIZE.bit_length() - 1, (size - 1).bit_length())
        width = next(width for width in range(log2, len(self.free)) if self.free[width])
        offset = self.free[width].pop(0)
        for half in range(width - 1, log2 - 1, -1):
            bisect.insort(self.free[half], offset + (1 << half))
        self.end = max(self.end, offset + (1 << log2))
        return offset | log2

    def root(self, addresses: list[int]) -> tuple[int, bytes]:
        """Allocates the root block. It lists the free blocks, so its size depends on itself.

        :param addresses: the addresses of blocks 1 onwards
        :returns: the root block's address and contents
        """
        for log2 in range(HEADER_SIZE.bit_length() - 1, ADDRESS_BITS):
            trial = copy.deepcopy(self)
            address = trial.allocate(1 << log2)
            table = [address, *addresses]
            padding = -len(table) % ADDRESSES_PER_PAGE
            content = struct.pack(f">II{len(table) + padding}I", len(table), 0, *table, *[0] * padding)
            content += struct.pack(">IB4sI", 1, 4, b"DSDB", 1)
            content += b"".join(struct.pack(f">I{len(offsets)}I", len(offsets), *offsets) for offsets in trial.free)
            if len(content) <= 1 << log2:
                self.free, self.end = trial.free, trial.end
                return address, content
        raise ValueError("the root block doesn't fit in the address space")


def split(sizes: list[int]) -> tuple[list[list[int]], list[int]]:
    """Splits one level of the B-tree into nodes. Each record that doesn't fit in a node any more goes up
    to the next level, between this node and the next.

    :param sizes: the space each record takes in a node
    :returns: the records of each node, and the records for the level above, as indices into ``sizes``
    :raises ValueError: if a record doesn't fit in a node
    """
    groups: list[list[int]] = [[]]
    separators: list[int] = []
    used = NODE_HEADER_SIZE
    for i, size in enumerate(sizes):
        if groups[-1] and used + size > PAGE_SIZE:
            separators.append(i)
            groups.append([])
            used = NODE_HEADER_SIZE
        else:
            groups[-1].append(i)
            used += size
    if not groups[-1]:
        # The last record went up, with no node after it: it takes the place of the record before
        groups[-1].append(separators.pop())
        separators.append(groups[-2].pop())
    if not all(groups) or any(NODE_HEADER_SIZE + sum(sizes[i] for i in group) > PAGE_SIZE for group in groups):
        raise ValueError("a .DS_Store record is too large for a node")
    return groups, separators


def btree_level(records: list[bytes], children: list[int] | None) -> tuple[list[bytes], list[bytes]]:
    """Packs one level of the B-tree.

    :param records: the records of this level, sorted
    :param children: ``None`` for leaf nodes, otherwise the node numbers before, between and after the records
    :returns: the nodes, and the records for the level above
    """
    pointers = [struct.pack(">I", child) for child in children] if children else [b""] * (len(records) + 1)
    groups, separators = split([len(pointers[i]) + len(record) for i, record in enumerate(records)])
    # An index node points at the child before each record, and at the child after the last one
    nodes = [
        struct.pack(">I", children[group[-1] + 1] if children else 0)
        + struct.pack(">I", len(group))
        + b"".join(pointers[i] + records[i] for i in group)
        for group in groups
    ]
    return nodes, [records[i] for i in separators]


def btree(records: list[bytes]) -> tuple[list[bytes], int]:
    """Packs the B-tree, level by level from the leaves up. Nodes are numbered from :data:`FIRST_NODE`
    in this order, so the root node is the last one.

    :param records: the records, sorted
    :returns: the nodes, and the number of index levels
    """
    nodes, separators = btree_level(records, None)
    index_levels = 0
    level_start = FIRST_NODE
    while separators:
        children = list(range(level_start, FIRST_NODE + len(nodes)))
        level_start = FIRST_NODE + len(nodes)
        level, separators = btree_level(separators, children)
        nodes += level
        index_levels += 1
    return nodes, index_levels


def ds_store(window: Window, background: bytes | None) -> bytes:
    """Builds the ``.DS_Store`` of the root folder.

    :param window: the window layout
    :param background: alias to the background picture, if any
    :returns: the file contents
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
    # Finder looks records up in this order, so a record out of order can't be found once the tree has
    # several nodes. Tested in Finder with names that sort differently in other orders: decomposed
    # UTF-16, ignoring case for characters with a one-character lower case, then with case, then by code.
    utf16 = {r.name: hfs.decomposed(r.name).encode("utf-16-be", "surrogatepass") for r in records}
    records.sort(
        key=lambda r: (
            "".join(c.lower() if len(c.lower()) == 1 else c for c in hfs.decomposed(r.name)).encode(
                "utf-16-be", "surrogatepass"
            ),
            utf16[r.name],
            r.code,
        )
    )

    nodes, index_levels = btree([record.encode() for record in records])
    database = struct.pack(">5I", FIRST_NODE + len(nodes) - 1, index_levels, len(records), len(nodes), PAGE_SIZE)

    allocator = Allocator()
    allocator.allocate(HEADER_SIZE)
    blocks = [database, *nodes]
    addresses = [allocator.allocate(len(block)) for block in blocks]
    root_address, root = allocator.root(addresses)

    # Offsets are relative to the end of the 4-byte alignment prefix. The header names the root
    # block twice; readers ignore the rest of it.
    body = bytearray(allocator.end)
    root_offset, root_size = root_address & ~SIZE_MASK, 1 << (root_address & SIZE_MASK)
    body[:HEADER_SIZE] = struct.pack(">4sIII", b"Bud1", root_offset, root_size, root_offset).ljust(HEADER_SIZE, b"\0")
    for address, content in [(root_address, root), *zip(addresses, blocks, strict=True)]:
        offset = address & ~SIZE_MASK
        body[offset : offset + len(content)] = content
    return struct.pack(">I", 1) + bytes(body)
