"""File names. HFS+ stores names in a variant of NFD; see :func:`thatsalotofdmg.hfs.decomposed`.
These tests compare with names stored by hdiutil and with lookups through the kernel."""

import random
import subprocess
import unicodedata
from collections.abc import Iterator
from pathlib import Path

import pytest

from thatsalotofdmg import hfs, udif

from support import macos, mount, root_names, run_cli

SURROGATES = range(0xD800, 0xE000)

TRICKY = [
    "a",
    "A",
    "\u00e9",
    "\u1ec7",
    "\u0301",
    "\u0323",
    "\u0302",
    "\u031b",
    "\u0345",
    "\u05b0",
    "\u0592",
    "\u093c",
    "\u094d",
    "\u1100",
    "\u1161",
    "\u11a8",
    "\uac00",
    "\ud55c",
    "\u2126",
    "\u212b",
    "\u2000",
    "\uf900",
    "\u20d0",
    "\u20e1",
    "\u0f71",
    "\u0f72",
    "\u0f80",
    "\U0001d165",
    "\U0001d16e",
    "\U0001d15e",
    "\U0001109a",
    "\U000110ba",
    "\U0001f3b5",
    "\u3099",
    "\u304b",
    "\u30ac",
    "\u0cc6",
    "\u0cd5",
    "\u0315",
    "\u035c",
    "\u0360",
    "\u1dc0",
    "\ufe20",
    "\U0001e000",
    "\U00016af0",
    ":",
]
"""Characters that exercise decomposition and canonical ordering, including the ranges HFS+ does not decompose."""


def random_names(count: int) -> list[str]:
    """:returns: ``count`` names of 1 to 7 characters from :data:`TRICKY`, with a fixed seed"""
    rng = random.Random(1)
    return ["".join(rng.choice(TRICKY) for _ in range(rng.randint(1, 7))) for _ in range(count)]


def check_against_macos(names: list[str], tmp_path: Path) -> None:
    """Creates a file for each name, has ``hdiutil`` copy them into an HFSX image, and
    compares the names it stored with :func:`thatsalotofdmg.hfs.decomposed`."""
    source = tmp_path / "source"
    source.mkdir()
    created = {}
    for i, name in enumerate(names):
        try:
            (source / f"{i:05d}_{name}").write_bytes(b"")
        except OSError:
            continue
        created[f"{i:05d}"] = name
    subprocess.run(
        ["hdiutil", "create", "-quiet", "-srcfolder", source, "-volname", "Names",
         "-fs", "HFSX", "-layout", "NONE", "-format", "UDTO", tmp_path / "reference"],
        check=True,
    )  # fmt: skip
    stored = {n[:5]: n[6:] for n in root_names((tmp_path / "reference.cdr").read_bytes()) if n[5:6] == "_"}
    mismatches = {
        name: (stored[key], hfs.decomposed(name))
        for key, name in created.items()
        if hfs.decomposed(name).replace(":", "/") != stored[key]
    }
    assert not mismatches
    # APFS rejects a few names, for example ones equal to another name after normalization
    assert len(created) > 0.9 * len(set(names))


@macos
def test_every_character_like_macos(tmp_path: Path) -> None:
    """Every character that NFD (current or Unicode 3.2) changes, and every combining mark."""
    candidates = [chr(code) for code in range(0x20, 0x110000) if code not in SURROGATES and chr(code) not in "/:"]
    check_against_macos(
        [
            char
            for char in candidates
            if unicodedata.normalize("NFD", char) != char
            or unicodedata.ucd_3_2_0.normalize("NFD", char) != char
            or unicodedata.combining(char)
        ],
        tmp_path,
    )


@macos
def test_combinations_like_macos(tmp_path: Path) -> None:
    check_against_macos(random_names(2000), tmp_path)


@pytest.fixture
def mounted_names(tmp_path: Path) -> Iterator[tuple[list[str], Path]]:
    extra = {"Caf\u00e9", "\ud55c\uae00", "a:b", "\uf900"}
    names = sorted({unicodedata.normalize("NFC", n) for n in random_names(300)} | extra)
    files = [hfs.file(f"{i:03d} {name}", name.encode()) for i, name in enumerate(names)]
    image = tmp_path / "names.dmg"
    image.write_bytes(udif.build(hfs.build(hfs.directory("Names", files), 0), "Apple_HFSX"))
    with mount(image) as mountpoint:
        yield names, mountpoint


@macos
def test_lookup_by_original_name(mounted_names: tuple[list[str], Path]) -> None:
    """The kernel converts the name being looked up itself. A file is only found if its
    stored name equals the kernel's conversion."""
    names, mountpoint = mounted_names
    for i, name in enumerate(names):
        assert (mountpoint / f"{i:03d} {name}").read_bytes() == name.encode()


@macos
def test_listing_returns_stored_names(mounted_names: tuple[list[str], Path]) -> None:
    names, mountpoint = mounted_names
    expected = {hfs.decomposed(f"{i:03d} {name}") for i, name in enumerate(names)}
    assert {path.name for path in mountpoint.iterdir()} == expected


def test_names_equal_once_decomposed() -> None:
    root = hfs.directory("Names", [hfs.file("Caf\u00e9", b""), hfs.file("Cafe\u0301", b"")])
    with pytest.raises(ValueError, match="same folder"):
        hfs.build(root, 0)


def test_name_too_long() -> None:
    hfs.hfs_name("x" * 255)
    with pytest.raises(ValueError, match="255"):
        hfs.hfs_name("\u00e9" * 128)


@macos
def test_extended_attributes_stop_the_build(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"")
    subprocess.run(["xattr", "-w", "com.example.test", "yes", source / "file"], check=True)
    result = run_cli(source, "-o", tmp_path / "out.dmg", "--name", "X")
    assert result.returncode != 0
    assert "com.example.test" in result.stderr
    assert not (tmp_path / "out.dmg").exists()
