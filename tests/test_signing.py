"""Code signatures: codesign inserts one before the trailer, and --unsign removes it."""

import hashlib
import struct
import subprocess
from pathlib import Path

import pytest

from thatsalotofdmg import hfs, udif

from support import USAGE_ERROR, macos, run_cli


def image() -> bytes:
    return udif.build(hfs.build(hfs.directory("Signed", [hfs.file("a", b"a")]), 0), "Apple_HFSX")


def test_unsigned_image_is_unchanged() -> None:
    assert udif.unsigned(image()) == image()


def test_signature_is_removed() -> None:
    """A blob stored like codesign stores a signature: before the trailer, with its offset and length in it."""
    unsigned, blob = image(), b"\xfa\xde\x0c\xc0" + bytes(100)
    offset = len(unsigned) - udif.TRAILER_SIZE
    trailer = bytearray(unsigned[offset:])
    struct.pack_into(">QQ", trailer, udif.CODE_SIGNATURE, offset, len(blob))
    assert udif.unsigned(unsigned[:offset] + blob + bytes(trailer)) == unsigned


def test_not_an_image() -> None:
    with pytest.raises(ValueError, match="UDIF"):
        udif.unsigned(bytes(1000))


@macos
def test_sign_ad_hoc_and_unsign(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"contents")
    for name, flags in [("unsigned", []), ("signed", ["--sign", "-"])]:
        result = run_cli(source, "-o", tmp_path / f"{name}.dmg", "--name", "Signed", *flags)
        assert result.returncode == 0, result.stderr

    signed, unsigned = (tmp_path / "signed.dmg"), (tmp_path / "unsigned.dmg")
    assert signed.read_bytes() != unsigned.read_bytes()
    subprocess.run(["codesign", "--verify", signed], check=True)
    subprocess.run(["hdiutil", "verify", "-quiet", signed], check=True)

    result = run_cli("--unsign", signed, "-o", tmp_path / "stripped.dmg")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "stripped.dmg").read_bytes() == unsigned.read_bytes()


def test_unsign_takes_no_build_options(tmp_path: Path) -> None:
    result = run_cli("--unsign", tmp_path / "a.dmg", "-o", tmp_path / "b.dmg", "--name", "X")
    assert result.returncode == USAGE_ERROR
    assert "--unsign only takes -o" in result.stderr


def test_build_needs_source_and_name(tmp_path: Path) -> None:
    result = run_cli("-o", tmp_path / "b.dmg")
    assert result.returncode == USAGE_ERROR
    assert "source, --name" in result.stderr


@macos
def test_ad_hoc_signature_is_reproducible(tmp_path: Path) -> None:
    """The identifier is the volume name and the hash of the unsigned image, not the file name."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"contents")
    for name in ("first.dmg", "second.dmg"):
        result = run_cli(source, "-o", tmp_path / name, "--name", "My App", "--sign", "-")
        assert result.returncode == 0, result.stderr
    assert (tmp_path / "first.dmg").read_bytes() == (tmp_path / "second.dmg").read_bytes()

    unsigned = udif.unsigned((tmp_path / "first.dmg").read_bytes())
    details = subprocess.run(
        ["codesign", "-dv", tmp_path / "first.dmg"], capture_output=True, text=True, check=True
    ).stderr
    assert f"Identifier=My App-{hashlib.sha256(unsigned).hexdigest()}" in details.splitlines()
