"""Extended attributes: read on macOS and Linux, and stored the way macOS stores them."""

import struct
import sys
from pathlib import Path

import pytest

from thatsalotofdmg import cli, hfs

from support import fsck, macos, mount, run_cli, set_attribute

FINDER_INFO = b"TEXTttxt" + struct.pack(">H", 0x4000) + bytes(22)

ATTRIBUTES = {
    "plain": {
        "com.example.small": b"yes",
        "com.example.odd": b"abc",
        "com.example.empty": b"",
        "com.example.\u00fcn\u00efcode": b"\xff",
        "com.example.inline": bytes(range(256)) * (hfs.MAX_INLINE_SIZE // 256) + bytes(hfs.MAX_INLINE_SIZE % 256),
    },
    "large": {"com.example.large": bytes(range(256)) * 8},
    "classic": {hfs.FINDER_INFO: FINDER_INFO, hfs.RESOURCE_FORK: b"resource" * 100},
    "script": {"com.apple.cs.CodeDirectory": b"\xfa\xde\x0c\x02", "com.apple.cs.CodeSignature": b"\xfa\xde\x0b\x01"},
    "folder": {"com.example.folder": b"1"},
    "none": {},
}
if sys.platform == "darwin":
    # Linux has no user attributes on symlinks, and ext4 keeps all attributes of a file in one block
    ATTRIBUTES["link"] = {"com.example.link": b"2"}
    # Enough for several nodes and an index node
    ATTRIBUTES["many"] = {f"com.example.{i:03}": bytes([i]) * 100 for i in range(200)}


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """:returns: a folder with :data:`ATTRIBUTES` set on its contents"""
    source = tmp_path / "source"
    source.mkdir()
    for name in ATTRIBUTES:
        path = source / name
        if name == "folder":
            path.mkdir()
        elif name == "link":
            path.symlink_to("plain")
        else:
            path.write_bytes(name.encode())
    for name, attributes in ATTRIBUTES.items():
        for key, value in attributes.items():
            set_attribute(source / name, key, value)
    # Bookkeeping of macOS, not copied
    set_attribute(source / "none", "com.apple.metadata:kMDItemWhereFroms", b"bplist00")
    set_attribute(source / "none", "com.apple.quarantine", b"0083;00000000;Safari;")
    set_attribute(source / "none", "com.apple.lastuseddate#PS", bytes(16))
    return source


def stored(attributes: dict[str, hfs.Contents]) -> dict[str, bytes]:
    return {name: bytes(value) for name, value in attributes.items()}


def test_read(source: Path) -> None:
    entries = {entry.name: entry for entry in cli.read_tree(source)}
    assert {name: stored(entries[name].attributes) for name in ATTRIBUTES} == ATTRIBUTES


@macos
def test_stored(source: Path, tmp_path: Path) -> None:
    image = tmp_path / "attributes.dmg"
    result = run_cli(source, "-o", image, "--name", "Attributes")
    assert result.returncode == 0, result.stderr
    assert "appears to be OK" in fsck(image)
    with mount(image) as mountpoint:
        assert {name: stored(cli.extended_attributes(mountpoint / name)) for name in ATTRIBUTES} == ATTRIBUTES
        assert (mountpoint / "classic").read_bytes() == b"classic"


def test_finder_info_keeps_own_codes_and_flags() -> None:
    entry = hfs.file("icon", b"", creator=b"icnC")
    entry.finder_flags = hfs.HAS_CUSTOM_ICON
    entry.attributes[hfs.FINDER_INFO] = FINDER_INFO
    info = hfs.finder_info(entry)
    assert info[:8] == b"TEXTicnC"
    assert struct.unpack_from(">H", info, hfs.FINDER_FLAGS) == (0x4000 | hfs.HAS_CUSTOM_ICON,)
    assert info[10:] == FINDER_INFO[10:]


def test_finder_info_size() -> None:
    entry = hfs.file("short", b"")
    entry.attributes[hfs.FINDER_INFO] = bytes(31)
    with pytest.raises(ValueError, match="31 bytes"):
        hfs.build(hfs.directory("T", [entry]), 0)


def test_resource_fork_on_folder() -> None:
    folder = hfs.directory("folder", [])
    folder.attributes[hfs.RESOURCE_FORK] = b"x"
    with pytest.raises(ValueError, match="resource forks"):
        hfs.build(hfs.directory("T", [folder]), 0)


def test_attribute_name_too_long() -> None:
    entry = hfs.file("long", b"")
    entry.attributes["x" * 128] = b""
    with pytest.raises(ValueError, match="127"):
        hfs.build(hfs.directory("T", [entry]), 0)
