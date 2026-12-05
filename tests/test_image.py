"""Builds disk images and checks them with hdiutil, fsck_hfs and the alias resolver on macOS."""

import struct
import subprocess
import zlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from thatsalotofdmg import finder, hfs, udif

from support import ds_store_blocks, ds_store_records, fsck, macos, mount

EPOCH = 1796450450

RESOLVE_ALIAS = """
ObjC.import('Foundation'); ObjC.import('CoreServices')
function run(argv) {
  const ref = $.CFURLCreateBookmarkDataFromAliasRecord($.kCFAllocatorDefault, $.NSData.dataWithContentsOfFile(argv[0]))
  const url = $.NSURL.URLByResolvingBookmarkDataOptionsRelativeToURLBookmarkDataIsStaleError(
    ObjC.castRefToObject(ref), 0x100, $(), Ref(), Ref())
  return url.isNil() ? '' : ObjC.unwrap(url.path)
}
"""


def sample_tree() -> list[hfs.Entry]:
    """:returns: a small tree with a nested folder, an executable, a symlink and a non-ASCII name"""
    return [
        hfs.directory("App.app", [hfs.directory("Contents", [hfs.file("Info.plist", b"<plist/>\n")])]),
        hfs.file("run", b"#!/bin/sh\necho hi\n", mode=0o755),
        hfs.file("Caf\u00e9.txt", b"x" * 10000),
        hfs.symlink("Applications", "/Applications"),
    ]


def build(
    children: list[hfs.Entry], epoch: int = EPOCH, name: str = "Test", compression: udif.Compression = udif.UDZO
) -> bytes:
    """:returns: a disk image of ``children``"""
    return udif.build(hfs.build(hfs.directory(name, children), epoch), "Apple_HFSX", compression)


compressions = pytest.mark.parametrize("compression", udif.COMPRESSIONS.values(), ids=udif.COMPRESSIONS)


@pytest.fixture(params=udif.COMPRESSIONS.values(), ids=list(udif.COMPRESSIONS))
def image(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    path = tmp_path / "test.dmg"
    path.write_bytes(build(sample_tree(), compression=request.param))
    return path


@pytest.fixture
def mounted(image: Path) -> Iterator[Path]:
    with mount(image) as mountpoint:
        yield mountpoint


@compressions
def test_reproducible(compression: udif.Compression) -> None:
    assert build(sample_tree(), compression=compression) == build(sample_tree(), compression=compression)


@compressions
def test_epoch_matters(compression: udif.Compression) -> None:
    assert build(sample_tree(), compression=compression) != build(sample_tree(), EPOCH + 1, compression=compression)


@macos
def test_verify(image: Path) -> None:
    subprocess.run(["hdiutil", "verify", "-quiet", image], check=True)


@macos
def test_fsck(image: Path) -> None:
    assert "appears to be OK" in fsck(image)


@macos
def test_fsck_many_entries(tmp_path: Path) -> None:
    """Enough entries for several levels of index nodes in the catalog."""
    folders = [hfs.directory(f"folder {i}", [hfs.file(f"file {j}", b"") for j in range(30)]) for i in range(100)]
    image = tmp_path / "many.dmg"
    image.write_bytes(build(folders))
    assert "appears to be OK" in fsck(image)


@macos
def test_contents(mounted: Path) -> None:
    assert (mounted / "App.app/Contents/Info.plist").read_bytes() == b"<plist/>\n"
    assert (mounted / "Caf\u00e9.txt").read_bytes() == b"x" * 10000
    assert (mounted / "run").stat().st_mode & 0o777 == 0o755
    assert (mounted / "Applications").readlink() == Path("/Applications")
    assert int((mounted / "run").stat().st_mtime) == EPOCH


@macos
def test_background_alias(tmp_path: Path) -> None:
    """The alias resolves to the background picture while another volume with the same
    dates is mounted, such as the image of another architecture from the same commit."""
    name = "Alias Test"
    picture = hfs.file("bg.png", b"not really a picture")
    background = hfs.directory(".background", [picture])
    root = hfs.directory(name, [background])
    hfs.assign_ids(root)
    alias = finder.alias(name, background, picture)
    image = tmp_path / "alias.dmg"
    image.write_bytes(udif.build(hfs.build(root, EPOCH), "Apple_HFSX"))
    alias_file = tmp_path / "alias"
    alias_file.write_bytes(alias)

    with mount(image) as mountpoint:
        resolve: list[str | Path] = ["osascript", "-l", "JavaScript", "-e", RESOLVE_ALIAS, alias_file]
        resolved = subprocess.run(resolve, capture_output=True, text=True, check=True).stdout.strip()
    assert resolved == f"{mountpoint}/.background/bg.png"


def png(width: int, height: int, dpi: int | None = None) -> bytes:
    """:returns: the start of a PNG file: the header and, with ``dpi``, a resolution chunk"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + bytes(4)

    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
    if dpi:
        per_meter = round(dpi / 0.0254)
        data += chunk(b"pHYs", struct.pack(">IIB", per_meter, per_meter, 1))
    return data


def tiff(width: int, height: int, dpi: int, order: str = "<") -> bytes:
    """:returns: the start of a TIFF file with size and resolution tags"""
    entries = [(256, 4, 1, width), (257, 3, 1, height), (282, 5, 1, 0), (296, 3, 1, 2)]
    resolution_offset = 8 + 2 + 12 * len(entries) + 4
    entries[2] = (282, 5, 1, resolution_offset)
    header = (b"II*\0" if order == "<" else b"MM\0*") + struct.pack(order + "I", 8)
    ifd = struct.pack(order + "H", len(entries))
    for tag, kind, count, value in entries:
        if kind == 3:
            ifd += struct.pack(order + "HHIH2x", tag, kind, count, value)
        else:
            ifd += struct.pack(order + "HHII", tag, kind, count, value)
    return header + ifd + bytes(4) + struct.pack(order + "II", dpi, 1)


def test_picture_size() -> None:
    assert finder.picture_size(png(700, 400)) == (700, 400)
    assert finder.picture_size(png(1400, 800, dpi=144)) == (700, 400)
    assert finder.picture_size(tiff(700, 400, dpi=72)) == (700, 400)
    assert finder.picture_size(tiff(1400, 800, dpi=144, order=">")) == (700, 400)
    with pytest.raises(ValueError, match="PNG and TIFF"):
        finder.picture_size(b"GIF89a")


def test_ds_store_records() -> None:
    """The leaf node holds the window records and icon positions, sorted case-insensitively."""
    data = finder.ds_store(finder.Window(icons={"b": (1, 2), "A": (3, 4)}), background=None)
    records = [(name, code) for name, code, _ in ds_store_records(data)]
    assert records == [(".", "bwsp"), (".", "icvp"), (".", "vSrn"), ("A", "Iloc"), ("b", "Iloc")]


def test_ds_store_order() -> None:
    """Finder's order, which differs from Python's case-insensitive orders: UTF-16, not code points, and
    names that only differ in case ordered by their UTF-16, after decomposing them."""
    names = ["\ufb01", "\U0001f3b5", "\u00ff", "\u0178", "\u00df", "ss", "B", "a"]
    data = finder.ds_store(finder.Window(icons=dict.fromkeys(names, (0, 0))), background=None)
    records = [name for name, code, _ in ds_store_records(data) if code == "Iloc"]
    assert records == ["a", "B", "ss", "Y\u0308", "y\u0308", "\u00df", "\U0001f3b5", "\ufb01"]


@pytest.mark.parametrize("count", [0, 40, 3000])
def test_ds_store_tree(count: int) -> None:
    """Enough icons, with long names, for no index level, one, and two."""
    icons = {f"{i:04d} {'Long Name ' * 5}{'x' if i % 2 else 'X'}": (i, 2 * i) for i in range(count)}
    data = finder.ds_store(finder.Window(icons=icons), background=b"alias" * 100)
    records = ds_store_records(data)
    positions = {name: value for name, code, value in records if code == "Iloc"}
    assert positions == icons
    assert [name for name, _, _ in records] == [".", ".", ".", *sorted(icons, key=lambda n: (n.lower(), n))]

    addresses, _ = ds_store_blocks(data)
    database = data[4 + (addresses[1] & ~31) :]
    root_node, index_levels, record_count, node_count, page_size = struct.unpack_from(">5I", database)
    assert (index_levels, record_count) == ({0: 0, 40: 1, 3000: 2}[count], count + 3)
    assert root_node == len(addresses) - 1 == node_count + 1
    assert page_size == finder.PAGE_SIZE


@pytest.mark.parametrize("count", [0, 3000])
def test_ds_store_allocator(count: int) -> None:
    """The header, the allocated blocks and the free blocks cover the address space exactly once."""
    data = finder.ds_store(finder.Window(icons={str(i): (i, i) for i in range(count)}), background=None)
    addresses, free = ds_store_blocks(data)
    blocks = [(0, 5)] + [(address & ~31, address & 31) for address in addresses]
    blocks += [(offset, log2) for log2, offsets in enumerate(free) for offset in offsets]
    position = 0
    for offset, log2 in sorted(blocks):
        assert offset == position
        assert offset % (1 << log2) == 0
        position += 1 << log2
    assert position == 1 << 31
    assert len(data) == 4 + max(offset + (1 << log2) for offset, log2 in blocks[: 1 + len(addresses)])


def test_volume_crc() -> None:
    """The CRC32 that :func:`hfs.build` puts together from parts is the CRC32 of the whole volume."""
    volume = hfs.build(hfs.directory("CRC", [hfs.file("a", b"contents"), hfs.file("b", bytes(range(256)) * 99)]), 0)
    assert volume.crc == zlib.crc32(joined(volume))


def joined(volume: udif.Volume) -> bytearray:
    """:returns: the pieces of ``volume`` copied into one buffer"""
    data = bytearray(volume.size)
    for offset, piece in volume.pieces:
        view = memoryview(piece)
        data[offset : offset + view.nbytes] = view
    return data


def test_volume_read() -> None:
    """Reading from the pieces gives the same bytes as the joined volume, for ranges inside one piece,
    across several, and in the zeros between them."""
    volume = udif.Volume([(512, b"a" * 1000), (1600, b"b" * 100), (1700, b"c" * 300)], 4096, 0)
    data = joined(volume)
    for start, end in [(0, 512), (600, 1000), (1000, 2048), (1650, 1750), (2000, 4096), (0, 4096)]:
        read = volume.read(start, end)
        assert (bytes(read) if read is not None else bytes(end - start)) == data[start:end]
        assert (read is None) == (not any(data[start:end]))


def test_no_attributes_file() -> None:
    volume = joined(hfs.build(hfs.directory("Test", sample_tree()), EPOCH))
    attributes_fork = hfs.VOLUME_HEADER_OFFSET + 112 + 80 * 3
    assert not any(volume[attributes_fork : attributes_fork + 80])
