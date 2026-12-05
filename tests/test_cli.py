"""Command line parsing, and a complete image with awkward names built through the command line."""

import argparse
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from thatsalotofdmg import cli, hfs

from support import ds_store_records, macos, mount, run_cli


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("+400+400", cli.Geometry(None, (400, 400))),
        ("700x400+400+400", cli.Geometry((700, 400), (400, 400))),
        ("700x400", cli.Geometry((700, 400), cli.DEFAULT_POSITION)),
    ],
)
def test_geometry(value: str, expected: cli.Geometry) -> None:
    assert cli.geometry(value) == expected


@pytest.mark.parametrize("value", ["", "700x", "x400", "700x400+1", "+1+2+3", "-1-1", "auto"])
def test_invalid_geometry(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        cli.geometry(value)


def test_place_name_ends_at_last_equals() -> None:
    assert cli.place("a=b,c=10,20") == ("a=b,c", (10, 20))
    assert cli.place("Unblock & Sign=313,280") == ("Unblock & Sign", (313, 280))


def test_file_name_ends_at_first_equals() -> None:
    assert cli.file_argument("README.txt=docs/a=b.txt") == ("README.txt", Path("docs/a=b.txt"))
    assert cli.file_argument("docs/README.txt") == ("README.txt", Path("docs/README.txt"))


def test_link() -> None:
    assert cli.link("Applications=/Applications") == ("Applications", "/Applications")


@pytest.mark.parametrize("value", ["=1,2", "a/b=1,2", ".=1,2", "..=1,2", "a=1", "a=x,2", "a=1,2,3", "a"])
def test_invalid_place(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        cli.place(value)


@pytest.mark.parametrize("value", ["sub/name=path", "=path", "..=path"])
def test_invalid_file_name(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        cli.file_argument(value)


AWKWARD = ["a b&c 'q'.txt", "Caf\u00e9", "x:y", "a=b,c", "\u3042\u3099", "\U0001f3b5"]
"""Names with spaces, shell characters, Unicode that HFS+ stores decomposed, ':', '=' and ','."""

PLACES = [f"{name}={10 * i},{20 * i}" for i, name in enumerate([*AWKWARD, "to & fro", "added"])]


@pytest.fixture(scope="module")
def awkward_image(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An image with :data:`AWKWARD` names, a link and an added file, built through the command line."""
    directory = tmp_path_factory.mktemp("awkward")
    source = directory / "source"
    source.mkdir()
    for name in AWKWARD:
        (source / name).write_bytes(name.encode())
    (directory / "extra file.txt").write_bytes(b"extra")
    image = directory / "awkward.dmg"
    places = [argument for value in PLACES for argument in ("--place", value)]
    result = run_cli(
        source, "-o", image, "--name", "Awkward Names",
        "--link", "to & fro=/Applications", "--file", f"added={directory / 'extra file.txt'}", *places,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    return image


@macos
def test_awkward_names_in_volume(awkward_image: Path) -> None:
    with mount(awkward_image) as mountpoint:
        for name in AWKWARD:
            assert (mountpoint / name).read_bytes() == name.encode()
        assert (mountpoint / "added").read_bytes() == b"extra"
        assert (mountpoint / "to & fro").readlink() == Path("/Applications")


@macos
def test_awkward_names_in_ds_store(awkward_image: Path) -> None:
    with mount(awkward_image) as mountpoint:
        records = ds_store_records((mountpoint / ".DS_Store").read_bytes())
    positions = {name: struct.unpack_from(">II", value, 4) for name, code, value in records if code == "Iloc"}
    assert positions == {hfs.decomposed(value.rpartition("=")[0]): cli.place(value)[1] for value in PLACES}


def test_timestamp_option_overrides_environment(tmp_path: Path) -> None:
    (tmp_path / "source").mkdir()
    for name, flags, env in [
        ("option", ["--timestamp", "1000"], {"SOURCE_DATE_EPOCH": "2000"}),
        ("environment", [], {"SOURCE_DATE_EPOCH": "1000"}),
        ("other", [], {"SOURCE_DATE_EPOCH": "2000"}),
    ]:
        result = run_cli(tmp_path / "source", "-o", tmp_path / f"{name}.dmg", "--name", "T", *flags, env=env)
        assert result.returncode == 0, result.stderr
    images = {name: (tmp_path / f"{name}.dmg").read_bytes() for name in ("option", "environment", "other")}
    assert images["option"] == images["environment"] != images["other"]


@pytest.mark.parametrize(("env", "message"), [({}, "--timestamp"), ({"SOURCE_DATE_EPOCH": "soon"}, "soon")])
def test_missing_or_invalid_timestamp(tmp_path: Path, env: dict[str, str], message: str) -> None:
    (tmp_path / "source").mkdir()
    result = run_cli(tmp_path / "source", "-o", tmp_path / "out.dmg", "--name", "T", env=env)
    assert result.returncode != 0
    assert message in result.stderr
    assert not (tmp_path / "out.dmg").exists()


@pytest.mark.parametrize(("image_format", "preset"), [("UDZO", "0"), ("UDZO", "10"), ("ULMO", "10")])
def test_invalid_compression_preset(tmp_path: Path, image_format: str, preset: str) -> None:
    (tmp_path / "source").mkdir()
    result = run_cli(
        tmp_path / "source",
        "-o",
        tmp_path / "out.dmg",
        "--name",
        "T",
        "--format",
        image_format,
        "--compression-preset",
        preset,
    )
    assert result.returncode != 0
    assert f"{image_format} compression presets are" in result.stderr
    assert not (tmp_path / "out.dmg").exists()


def test_compression_preset(tmp_path: Path) -> None:
    """The default preset is the same as passing it, and another preset gives another image."""
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "file").write_bytes(bytes(range(256)) * 1000)
    for name, flags in [
        ("default", []),
        ("six", ["--compression-preset", "6"]),
        ("one", ["--compression-preset", "1"]),
    ]:
        result = run_cli(tmp_path / "source", "-o", tmp_path / f"{name}.dmg", "--name", "T", *flags)
        assert result.returncode == 0, result.stderr
    images = {name: (tmp_path / f"{name}.dmg").read_bytes() for name in ("default", "six", "one")}
    assert images["default"] == images["six"] != images["one"]


@pytest.mark.parametrize("option", ["--file", "--volume-icon", "--background"])
@pytest.mark.parametrize("link_component", ["file", "directory"])
def test_asset_symlink_cannot_embed_private_file(tmp_path: Path, option: str, link_component: str) -> None:
    source = tmp_path / "source"
    source.mkdir()
    private = tmp_path / "private"
    private.mkdir()
    (private / "asset").write_bytes(b"PRIVATE_BUILD_SECRET")
    if link_component == "file":
        asset = tmp_path / "asset"
        asset.symlink_to(private / "asset")
    else:
        linked_directory = tmp_path / "assets"
        linked_directory.symlink_to(private, target_is_directory=True)
        asset = linked_directory / "asset"
    argument = f"asset={asset}" if option == "--file" else str(asset)
    output = tmp_path / "out.dmg"

    result = run_cli(source, "-o", output, "--name", "Audit", option, argument, "--geometry", "1x1")

    assert result.returncode != 0
    assert "symbolic links" in result.stderr
    assert not output.exists()


def test_source_tree_symlink_is_stored_without_reading_target(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    private = tmp_path / "private"
    private.write_bytes(b"PRIVATE_BUILD_SECRET")
    (source / "asset").symlink_to(private)

    (entry,) = cli.read_tree(source)

    assert entry.data == str(private).encode()
    assert b"PRIVATE_BUILD_SECRET" not in entry.data


def test_source_directory_symlink_is_rejected(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir()
    (private / "asset").write_bytes(b"PRIVATE_BUILD_SECRET")
    source = tmp_path / "source"
    source.symlink_to(private, target_is_directory=True)
    output = tmp_path / "out.dmg"

    result = run_cli(source, "-o", output, "--name", "Audit")

    assert result.returncode != 0
    assert "symbolic links" in result.stderr
    assert not output.exists()


def test_opened_file_extended_attributes_are_rejected(tmp_path: Path) -> None:
    asset = tmp_path / "asset"
    asset.write_bytes(b"asset")
    if sys.platform == "darwin":
        subprocess.run(["xattr", "-w", "com.example.audit", "1", asset], check=True)
    else:
        os.setxattr(asset, "user.example.audit", b"1")

    with pytest.raises(cli.InputError, match="extended attributes"):
        cli.read_file("asset", asset)


@macos
def test_macos_system_tmp_alias_is_accepted() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        root = Path(directory)
        source = root / "source"
        source.mkdir()
        output = root / "out.dmg"

        result = run_cli(source, "-o", output, "--name", "Audit")

        assert result.returncode == 0, result.stderr
        assert output.exists()
