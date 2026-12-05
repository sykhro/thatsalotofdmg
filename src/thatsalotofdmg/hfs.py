"""Writes a read-only HFSX volume.

Each file occupies one extent, so the extents overflow B-tree is empty. There is
no journal and no attributes B-tree. HFSX compares catalog names as binary UTF-16,
so no case-folding table is needed. Reference: Apple Technical Note TN1150.
"""

import hashlib
import stat
import struct
import unicodedata
from dataclasses import dataclass, field
from enum import IntEnum
from itertools import groupby, pairwise

BLOCK = 4096
NODE = 4096
VOLUME_HEADER_OFFSET = 1024
VOLUME_HEADER_SIZE = 512

BMP_END = 0xFFFF
"""Last character of the Basic Multilingual Plane."""

NOT_DECOMPOSED = (range(0x2000, 0x3000), range(0xF900, 0xFB00))
"""Ranges that HFS+ never decomposes, besides characters above :data:`BMP_END`."""

HFS_EPOCH = 2082844800
"""Seconds between 1904-01-01, the HFS epoch, and 1970-01-01."""

SIGNATURE = b"HX"
VERSION = 5
LAST_MOUNTED_VERSION = b"10.0"
"""Written by macOS for volumes that are not journaled."""

VOLUME_UNMOUNTED = 0x00000100
UNUSED_NODES_ZEROED = 0x80000000
"""Volume attribute: unused B-tree nodes are zero-filled."""

MAC_ROMAN = 1 << 0
"""Bit in the volume's text encoding bitmap."""

CLUMP_SIZE = 65536
MAX_NAME_LENGTH = 255

ROOT_PARENT_ID = 1
ROOT_ID = 2
FIRST_USER_ID = 16

THREAD_EXISTS = 0x0002
HAS_FOLDER_COUNT = 0x0010
"""Folder record flag: the folder count field is valid. ``fsck_hfs`` requires it on HFSX."""

HAS_CUSTOM_ICON = 0x0400

UNKNOWN_ID = 99
"""Owner and group ID 99, "unknown". macOS mounts disk images with ownership ignored."""

CATALOG_MAX_KEY_LENGTH = 516
EXTENTS_MAX_KEY_LENGTH = 10
BINARY_COMPARE = 0xBC
"""Catalog key comparison of HFSX volumes."""

BIG_KEYS = 0x2
VARIABLE_INDEX_KEYS = 0x4


class RecordType(IntEnum):
    FOLDER = 1
    FILE = 2
    FOLDER_THREAD = 3
    FILE_THREAD = 4


class NodeKind(IntEnum):
    LEAF = -1
    INDEX = 0
    HEADER = 1


@dataclass
class Entry:
    """A folder, file or symlink in the volume.

    :ivar name: name in its parent folder
    :ivar mode: POSIX mode, including the file type bits
    :ivar data: file contents, or the target of a symlink
    :ivar children: folder contents
    :ivar finder_flags: Finder flags, such as :data:`HAS_CUSTOM_ICON`
    :ivar file_type: classic Mac OS file type
    :ivar creator: classic Mac OS creator code
    :ivar cnid: catalog node ID, set by :func:`assign_ids`
    :ivar start_block: first allocation block of the contents, set by :func:`build`
    """

    name: str
    mode: int
    data: bytes = b""
    children: list[Entry] = field(default_factory=list)
    finder_flags: int = 0
    file_type: bytes = bytes(4)
    creator: bytes = bytes(4)
    cnid: int = 0
    start_block: int = 0

    @property
    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.mode)


def directory(name: str, children: list[Entry], mode: int = 0o755) -> Entry:
    """:returns: a folder entry"""
    return Entry(name, stat.S_IFDIR | mode, children=children)


def file(name: str, data: bytes, mode: int = 0o644, creator: bytes = bytes(4)) -> Entry:
    """:returns: a regular file entry"""
    return Entry(name, stat.S_IFREG | mode, data=data, creator=creator)


def symlink(name: str, target: str) -> Entry:
    """:returns: a symlink: a file with type ``slnk``, creator ``rhap`` and the target as its contents"""
    return Entry(name, stat.S_IFLNK | 0o755, data=target.encode(), file_type=b"slnk", creator=b"rhap")


def decomposed(name: str) -> str:
    """Converts ``name`` to the decomposed form HFS+ stores, which is not NFD.

    The kernel converts names in ``utf8_decodestr``, one UTF-16 code unit at a time.
    Line numbers refer to xnu-12377.121.6:

    - Each code unit is decomposed if ``unicode_decomposeable`` finds it in
      ``__CFUniCharDecomposableBitmap`` (``vfs_utfconv.c`` lines 554-566, 116-134;
      ``vfs_utfconvdata.h`` line 529). The bitmap has no entries for U+2000-2FFF,
      U+F900-FAFF and surrogates, so these ranges and all characters above U+FFFF
      are never decomposed. For all other characters, the decompositions equal
      those of Unicode 3.2.
    - ``push`` collects each run of combining marks, and ``prioritysort`` bubble-sorts
      the run by the class from ``get_combining_class`` (``vfs_utfconv.c`` lines
      393-408, 1080-1118, 143-154). Characters in U+2000-2FFF keep their combining
      class and are sorted too. Surrogates have class 0, so characters above U+FFFF
      end a run.

    Source: https://github.com/apple-oss-distributions/xnu/blob/xnu-12377.121.6/bsd/vfs/vfs_utfconv.c
    ``tests/test_names.py`` compares the result with names stored by ``hdiutil``.

    :returns: the decomposed name
    """
    ucd = unicodedata.ucd_3_2_0

    def combining(char: str) -> int:
        return 0 if ord(char) > BMP_END else ucd.combining(char)

    chars = "".join(
        char
        if ord(char) > BMP_END or any(ord(char) in excluded for excluded in NOT_DECOMPOSED)
        else ucd.normalize("NFD", char)
        for char in name
    )
    # prioritysort: stable sort of each run of combining marks by class
    return "".join(
        "".join(sorted(run, key=combining)) if is_mark else "".join(run)
        for is_mark, run in groupby(chars, key=lambda char: combining(char) != 0)
    )


def hfs_name(name: str) -> bytes:
    """:returns: the on-disk name: :func:`decomposed` in UTF-16, with ':' stored as '/'
        (HFS+ uses ':' as its path separator)
    :raises ValueError: if the name is longer than 255 code units"""
    encoded = decomposed(name).replace(":", "/").encode("utf-16-be", "surrogatepass")
    if len(encoded) > 2 * MAX_NAME_LENGTH:
        raise ValueError(f"name longer than {MAX_NAME_LENGTH} UTF-16 code units once decomposed: {name!r}")
    return encoded


def catalog_key(parent: int, name: bytes) -> bytes:
    """:returns: the catalog B-tree key of an entry or, with an empty name, of its thread record"""
    return struct.pack(">HIH", 6 + len(name), parent, len(name) // 2) + name


def sort_key(key: bytes) -> tuple[int, tuple[int, ...]]:
    """:returns: the ordering HFSX uses for catalog keys: parent ID, then UTF-16 code units"""
    (parent,) = struct.unpack_from(">I", key, 2)
    name = key[8:]
    return parent, struct.unpack(f">{len(name) // 2}H", name)


def blocks_for(size: int) -> int:
    """:returns: the number of allocation blocks needed for ``size`` bytes"""
    return -(-size // BLOCK)


def fork(size: int, start: int, blocks: int) -> bytes:
    """:returns: fork data describing one contiguous extent"""
    extents = struct.pack(">II", start, blocks) if blocks else b""
    return struct.pack(">QII", size, 0, blocks) + extents.ljust(64, b"\0")


class BTree:
    """Writes a B-tree file from sorted records: a header node, then leaf nodes filled
    in order, then index levels up to the root. Nodes are never split or rebalanced.

    :param max_key_length: longest key the tree allows
    :param compare_type: key comparison, such as :data:`BINARY_COMPARE`
    :param attributes: B-tree attribute bits, such as :data:`BIG_KEYS`
    """

    def __init__(self, max_key_length: int, compare_type: int, attributes: int) -> None:
        self.max_key_length = max_key_length
        self.compare_type = compare_type
        self.attributes = attributes

    @staticmethod
    def node(kind: NodeKind, height: int, records: list[bytes], flink: int = 0, blink: int = 0) -> bytes:
        """:returns: one node, with its record offsets stored backwards at the end"""
        body = struct.pack(">IIbBHH", flink, blink, kind, height, len(records), 0)
        offsets = [len(body)]
        for record in records:
            body += record
            offsets.append(len(body))
        return body.ljust(NODE - 2 * len(offsets), b"\0") + struct.pack(f">{len(offsets)}H", *reversed(offsets))

    def level(
        self, records: list[tuple[bytes, bytes]], first_node: int, kind: NodeKind, height: int
    ) -> tuple[list[bytes], list[tuple[bytes, bytes]]]:
        """Packs one level of the tree.

        :param records: key and data pairs, sorted
        :param first_node: node number of the first node in this level
        :param kind: leaf or index nodes
        :param height: 1 for leaf nodes, increasing towards the root
        :returns: the nodes, and the index records pointing at them
        """
        # A node holds its 14-byte descriptor, the records, and one 2-byte offset per record
        # plus one for the free space
        empty_node = 14 + 2
        groups: list[list[tuple[bytes, bytes]]] = [[]]
        used = empty_node
        for key, value in records:
            size = len(key) + len(value) + 2
            if groups[-1] and used + size > NODE:
                groups.append([])
                used = empty_node
            groups[-1].append((key, value))
            used += size
        nodes, index = [], []
        for i, group in enumerate(groups):
            number = first_node + i
            flink = number + 1 if i + 1 < len(groups) else 0
            blink = number - 1 if i else 0
            nodes.append(self.node(kind, height, [k + v for k, v in group], flink, blink))
            index.append((group[0][0], struct.pack(">I", number)))
        return nodes, index

    def build(self, records: list[tuple[bytes, bytes]]) -> bytes:
        """:param records: key and data pairs, sorted
        :returns: the B-tree file"""
        levels: list[list[bytes]] = []
        next_node = 1
        current, kind, height = records, NodeKind.LEAF, 1
        while current:
            nodes, index = self.level(current, next_node, kind, height)
            levels.append(nodes)
            next_node += len(nodes)
            if len(nodes) == 1:
                break
            current, kind, height = index, NodeKind.INDEX, height + 1

        leaves = len(levels[0]) if levels else 0
        header = struct.pack(
            ">HIIIIHHIIHIBBI64s",
            len(levels), next_node - 1 if levels else 0, len(records),
            1 if leaves else 0, leaves,
            NODE, self.max_key_length, next_node, 0, 0,
            next_node * NODE, 0, self.compare_type, self.attributes, b"",
        )  # fmt: skip
        used = bytearray(NODE - 14 - len(header) - 128 - 8)
        for n in range(next_node):
            used[n // 8] |= 0x80 >> (n % 8)
        header_node = self.node(NodeKind.HEADER, 0, [header, bytes(128), bytes(used)])
        return header_node + b"".join(node for nodes in levels for node in nodes)


CATALOG = BTree(CATALOG_MAX_KEY_LENGTH, BINARY_COMPARE, BIG_KEYS | VARIABLE_INDEX_KEYS)
EXTENTS = BTree(EXTENTS_MAX_KEY_LENGTH, 0, BIG_KEYS)


def assign_ids(root: Entry) -> list[tuple[int, Entry]]:
    """Assigns catalog node IDs in catalog order. The IDs only depend on the names,
    so they are known before :func:`build`, for example for an alias.

    :param root: the root folder
    :returns: every entry below the root, with the ID of its parent
    """
    root.cnid = ROOT_ID
    entries: list[tuple[int, Entry]] = []

    def visit(folder: Entry) -> None:
        for child in sorted(folder.children, key=lambda e: sort_key(catalog_key(0, hfs_name(e.name)))):
            child.cnid = FIRST_USER_ID + len(entries)
            entries.append((folder.cnid, child))
            if child.is_dir:
                visit(child)

    visit(root)
    return entries


def catalog(root: Entry, entries: list[tuple[int, Entry]], date: int) -> list[tuple[bytes, bytes]]:
    """:returns: the catalog records of all entries and their threads, sorted
    :raises ValueError: if two entries in one folder have the same name once decomposed"""
    records = []
    dates = struct.pack(">5I", date, date, date, date, 0)

    def add(parent: int, entry: Entry) -> None:
        name = hfs_name(entry.name)
        bsd = struct.pack(">IIBBHI", UNKNOWN_ID, UNKNOWN_ID, 0, 0, entry.mode, 0)
        if entry.is_dir:
            subfolders = sum(1 for child in entry.children if child.is_dir)
            info = struct.pack(">4hH2hH", 0, 0, 0, 0, entry.finder_flags, 0, 0, 0)
            record = struct.pack(">hHII", RecordType.FOLDER, HAS_FOLDER_COUNT, len(entry.children), entry.cnid)
            record += dates + bsd + info + bytes(16) + struct.pack(">II", 0, subfolders)
            thread_type = RecordType.FOLDER_THREAD
        else:
            info = struct.pack(">4s4sH2hH", entry.file_type, entry.creator, entry.finder_flags, 0, 0, 0)
            record = struct.pack(">hHII", RecordType.FILE, THREAD_EXISTS, 0, entry.cnid)
            record += dates + bsd + info + bytes(16) + struct.pack(">II", 0, 0)
            record += fork(len(entry.data), entry.start_block, blocks_for(len(entry.data))) + fork(0, 0, 0)
            thread_type = RecordType.FILE_THREAD
        records.append((catalog_key(parent, name), record))
        thread = struct.pack(">hhIH", thread_type, 0, parent, len(name) // 2) + name
        records.append((catalog_key(entry.cnid, b""), thread))

    add(ROOT_PARENT_ID, root)
    for parent, entry in entries:
        add(parent, entry)
    records.sort(key=lambda r: sort_key(r[0]))
    for (key, _), (next_key, _) in pairwise(records):
        if key == next_key:
            name = key[8:].decode("utf-16-be", "surrogatepass")
            raise ValueError(f"two entries named {name!r} in the same folder once decomposed")
    return records


@dataclass(frozen=True)
class Layout:
    """Sizes of the parts of the volume, in allocation blocks. Block 0 holds the volume
    header, followed by the allocation bitmap, the extents and catalog B-trees, the file
    contents, and finally the block with the alternate volume header.
    """

    bitmap_blocks: int
    extents_blocks: int
    catalog_blocks: int
    data_blocks: int

    @classmethod
    def compute(cls, extents_blocks: int, catalog_blocks: int, data_blocks: int) -> Layout:
        """:returns: the layout with an allocation bitmap large enough to cover the volume, itself included"""
        bitmap_blocks = 1
        while blocks_for(-(-cls(bitmap_blocks, extents_blocks, catalog_blocks, data_blocks).total_blocks // 8)) > (
            bitmap_blocks
        ):
            bitmap_blocks += 1
        return cls(bitmap_blocks, extents_blocks, catalog_blocks, data_blocks)

    @property
    def extents_start(self) -> int:
        return 1 + self.bitmap_blocks

    @property
    def catalog_start(self) -> int:
        return self.extents_start + self.extents_blocks

    @property
    def data_start(self) -> int:
        return self.catalog_start + self.catalog_blocks

    @property
    def data_end(self) -> int:
        return self.data_start + self.data_blocks

    @property
    def total_blocks(self) -> int:
        return self.data_end + 1

    def bitmap(self) -> bytes:
        """:returns: the allocation bitmap: every block up to the end of the contents, and the last one"""
        bitmap = bytearray(self.bitmap_blocks * BLOCK)
        for block in [*range(self.data_end), self.total_blocks - 1]:
            bitmap[block // 8] |= 0x80 >> (block % 8)
        return bytes(bitmap)


def volume_header(layout: Layout, date: int, entries: list[tuple[int, Entry]], volume_id: bytes) -> bytes:
    """:param layout: the layout of the volume
    :param date: HFS date for all dates in the header
    :param entries: every entry below the root
    :param volume_id: the 8-byte volume UUID
    :returns: the volume header"""
    files = sum(1 for _, e in entries if not e.is_dir)
    header = struct.pack(
        ">2sHI4sI4I2I3I4IIQ6I8s",
        SIGNATURE, VERSION, UNUSED_NODES_ZEROED | VOLUME_UNMOUNTED, LAST_MOUNTED_VERSION, 0,
        date, date, 0, date,
        files, len(entries) - files,
        BLOCK, layout.total_blocks, 0,
        layout.data_end, CLUMP_SIZE, CLUMP_SIZE, FIRST_USER_ID + len(entries),
        1, MAC_ROMAN,
        0, 0, 0, 0, 0, 0, volume_id,
    )  # fmt: skip
    header += fork(layout.bitmap_blocks * BLOCK, 1, layout.bitmap_blocks)
    header += fork(layout.extents_blocks * BLOCK, layout.extents_start, layout.extents_blocks)
    header += fork(layout.catalog_blocks * BLOCK, layout.catalog_start, layout.catalog_blocks)
    header += fork(0, 0, 0) * 2
    assert len(header) == VOLUME_HEADER_SIZE
    return header


def build(root: Entry, epoch: int) -> bytes:
    """Writes the volume, laid out as described in :class:`Layout`.

    :param root: the root folder, whose name is the volume name
    :param epoch: Unix timestamp for every date in the volume
    :returns: the raw volume
    :raises ValueError: for names that HFS+ can't store
    """
    date = epoch + HFS_EPOCH
    entries = assign_ids(root)
    contents = [e for _, e in entries if not e.is_dir and e.data]

    extents_file = EXTENTS.build([])
    catalog_blocks = blocks_for(len(CATALOG.build(catalog(root, entries, date))))
    data_blocks = sum(blocks_for(len(e.data)) for e in contents)
    layout = Layout.compute(blocks_for(len(extents_file)), catalog_blocks, data_blocks)

    position = layout.data_start
    for entry in contents:
        entry.start_block = position
        position += blocks_for(len(entry.data))
    # Second pass with the final start blocks. The record sizes don't change.
    catalog_file = CATALOG.build(catalog(root, entries, date))
    assert blocks_for(len(catalog_file)) == catalog_blocks

    image = bytearray(layout.total_blocks * BLOCK)
    parts = [(1, layout.bitmap()), (layout.extents_start, extents_file), (layout.catalog_start, catalog_file)]
    for start, content in [*parts, *[(e.start_block, e.data) for e in contents]]:
        image[start * BLOCK : start * BLOCK + len(content)] = content

    header = volume_header(layout, date, entries, hashlib.sha256(image).digest()[:8])
    image[VOLUME_HEADER_OFFSET : VOLUME_HEADER_OFFSET + VOLUME_HEADER_SIZE] = header
    image[-VOLUME_HEADER_OFFSET : -VOLUME_HEADER_OFFSET + VOLUME_HEADER_SIZE] = header
    return bytes(image)
