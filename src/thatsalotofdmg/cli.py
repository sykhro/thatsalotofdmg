"""Command line interface."""

import argparse
import ctypes
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from . import finder, hfs, udif

IGNORED_ATTRIBUTES = {"com.apple.provenance"}
"""Extended attributes that are dropped without an error. macOS adds
``com.apple.provenance`` to files written by many processes."""

XATTR_NOFOLLOW = 0x0001


class InputError(Exception):
    """The input can't be stored in the image."""


def extended_attributes(path: Path) -> list[str]:
    """:returns: the names of the extended attributes of ``path`` itself, not of a symlink's target"""
    if sys.platform == "linux":
        return os.listxattr(path, follow_symlinks=False)
    # macOS: ssize_t listxattr(const char *path, char *namebuf, size_t size, int options)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.listxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
    libc.listxattr.restype = ctypes.c_ssize_t
    encoded = os.fsencode(path)
    size = libc.listxattr(encoded, None, 0, XATTR_NOFOLLOW)
    if size < 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno), str(path))
    buffer = ctypes.create_string_buffer(size)
    libc.listxattr(encoded, buffer, size, XATTR_NOFOLLOW)
    return [os.fsdecode(name) for name in buffer.raw.split(b"\0") if name]


def check_attributes(path: Path) -> None:
    """The volume has no attributes B-tree, and dropping extended attributes can break
    code signatures or Finder metadata.

    :raises InputError: if ``path`` has extended attributes
    """
    if attributes := sorted(set(extended_attributes(path)) - IGNORED_ATTRIBUTES):
        raise InputError(f"{path}: extended attributes aren't supported: {', '.join(attributes)}")


def read_tree(path: Path) -> list[hfs.Entry]:
    """:returns: the contents of the folder at ``path``, recursively
    :raises InputError: for extended attributes and file types other than folders, files and symlinks"""
    entries = []
    for child in sorted(path.iterdir()):
        check_attributes(child)
        info = child.lstat()
        permissions = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            entries.append(hfs.symlink(child.name, str(child.readlink())))
        elif stat.S_ISDIR(info.st_mode):
            entries.append(hfs.directory(child.name, read_tree(child), permissions))
        elif stat.S_ISREG(info.st_mode):
            entries.append(hfs.file(child.name, child.read_bytes(), permissions))
        else:
            raise InputError(f"{child}: unsupported file type")
    return entries


def read_file(name: str, path: Path, creator: bytes = bytes(4)) -> hfs.Entry:
    """:returns: the file at ``path`` as an entry called ``name``
    :raises InputError: for extended attributes"""
    check_attributes(path)
    return hfs.file(name, path.read_bytes(), stat.S_IMODE(path.stat().st_mode), creator)


DEFAULT_SIZE = (640, 400)
DEFAULT_POSITION = (100, 100)

GEOMETRY = re.compile(r"(?:(\d+)x(\d+))?(?:\+(\d+)\+(\d+))?")


class Geometry(NamedTuple):
    """Window size and position in points. A size of ``None`` means the size of the background."""

    size: tuple[int, int] | None
    position: tuple[int, int]


def geometry(value: str) -> Geometry:
    """Parses ``--geometry``: ``[WIDTHxHEIGHT][+X+Y]``, like X11 geometries."""
    match = GEOMETRY.fullmatch(value)
    if not value or not match:
        raise argparse.ArgumentTypeError(f"expected [WIDTHxHEIGHT][+X+Y], such as 700x400+100+100, got {value!r}")
    width, height, x, y = match.groups()
    size = (int(width), int(height)) if width else None
    position = (int(x), int(y)) if x else DEFAULT_POSITION
    return Geometry(size, position)


def item_name(name: str) -> str:
    """:returns: ``name``, if it can name an item at the root of the volume"""
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        raise argparse.ArgumentTypeError(f"invalid name {name!r}")
    return name


def link(value: str) -> tuple[str, str]:
    """Parses ``--link NAME=TARGET``. The name ends at the first '='."""
    name, sep, target = value.partition("=")
    if not sep or not target:
        raise argparse.ArgumentTypeError(f"expected NAME=TARGET, got {value!r}")
    return item_name(name), target


def file_argument(value: str) -> tuple[str, Path]:
    """Parses ``--file [NAME=]PATH``. The name ends at the first '='; without one, the file keeps its name."""
    name, sep, path = value.partition("=")
    if not sep:
        name, path = Path(value).name, value
    return item_name(name), Path(path)


def place(value: str) -> tuple[str, tuple[int, int]]:
    """Parses ``--place NAME=X,Y``. The name ends at the last '=', so it may contain '=' and ','."""
    name, sep, position = value.rpartition("=")
    x, comma, y = position.partition(",")
    if not sep or not comma or not x.isdigit() or not y.isdigit():
        raise argparse.ArgumentTypeError(f"expected NAME=X,Y, got {value!r}")
    return item_name(name), (int(x), int(y))


def window_size(size: tuple[int, int] | None, background: bytes | None) -> tuple[int, int]:
    """:param size: the size from ``--geometry``, or ``None`` for the size of the background
    :returns: the window size in points
    :raises InputError: if the size of the background can't be read"""
    if size is not None:
        return size
    if background is None:
        return DEFAULT_SIZE
    try:
        return finder.picture_size(background)
    except ValueError as error:
        raise InputError(f"can't read the background's size ({error}), pass --geometry WIDTHxHEIGHT") from error


def parser() -> argparse.ArgumentParser:
    """:returns: the argument parser"""
    parser = argparse.ArgumentParser(prog="thatsalotofdmg", description="Byte-for-byte reproducible macOS disk images.")
    parser.add_argument("source", type=Path, nargs="?", help="folder whose contents become the root of the volume")
    parser.add_argument("-o", "--output", type=Path, required=True, help="disk image to write")
    parser.add_argument("--name", type=item_name, help="volume name (required to build an image)")
    parser.add_argument(
        "--format",
        choices=udif.COMPRESSIONS,
        default="UDZO",
        help="UDZO compresses with zlib (default), ULMO with LZMA: smaller, slower to read, needs macOS 10.15",
    )
    parser.add_argument(
        "--compression-preset",
        type=int,
        metavar="PRESET",
        help="compression preset: "
        + ", ".join(
            f"{c.presets.start}-{c.presets.stop - 1} for {c.format} (default {c.default_preset})"
            for c in udif.COMPRESSIONS.values()
        ),
    )
    parser.add_argument(
        "--sign",
        metavar="IDENTITY",
        help="sign the image with codesign and a secure timestamp, such as "
        "'Developer ID Application: Name (TEAMID)', or '-' to sign ad hoc (macOS only)",
    )
    parser.add_argument(
        "--unsign",
        type=Path,
        metavar="IMAGE",
        help="instead of building an image, write IMAGE without its code signature, to compare a signed image "
        "with an unsigned build",
    )
    parser.add_argument(
        "--timestamp",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Unix time for all dates in the volume (default: $SOURCE_DATE_EPOCH)",
    )
    parser.add_argument("--volume-icon", type=Path, metavar="ICNS", help="volume icon")
    parser.add_argument("--background", type=Path, metavar="PICTURE", help="window background, PNG or TIFF")
    parser.add_argument(
        "--geometry",
        type=geometry,
        default=Geometry(None, DEFAULT_POSITION),
        metavar="[WxH][+X+Y]",
        help="window size and position on screen in points, such as 700x400+100+100. Without a size, the "
        "window has the size of the background, or 640x400 without one. Careful: Finder shows its status and "
        "path bars if the user has enabled them, whatever the image says, and they cover the bottom of the "
        "window. Keep icons and labels away from the bottom edge.",
    )
    parser.add_argument("--icon-size", type=int, default=128, metavar="POINTS", help="icon size (default 128)")
    parser.add_argument("--text-size", type=int, default=12, metavar="POINTS", help="label size (default 12)")
    parser.add_argument(
        "--link",
        type=link,
        action="append",
        default=[],
        metavar="NAME=TARGET",
        help="add a symlink to the root of the volume; NAME ends at the first '='",
    )
    parser.add_argument(
        "--file",
        type=file_argument,
        action="append",
        default=[],
        metavar="[NAME=]PATH",
        help="add a file to the root of the volume, as NAME or under its own name; NAME ends at the first '='",
    )
    parser.add_argument(
        "--place",
        type=place,
        action="append",
        default=[],
        metavar="NAME=X,Y",
        help="position of the icon of an item at the root, in points from the top left corner of the window to the "
        "center of the icon; NAME ends at the last '=', so it may contain '=' and ','",
    )
    return parser


def build(args: argparse.Namespace, epoch: int) -> bytes:
    """:returns: the disk image described by the command line arguments
    :raises InputError: for input that can't be stored
    :raises ValueError: for names that HFS+ can't store, or too many icon positions"""
    children = read_tree(args.source)
    children += [hfs.symlink(name, target) for name, target in args.link]
    children += [read_file(name, path) for name, path in args.file]
    root = hfs.directory(args.name, children)
    if args.volume_icon:
        children.append(read_file(".VolumeIcon.icns", args.volume_icon, creator=b"icnC"))
        root.finder_flags |= hfs.HAS_CUSTOM_ICON
    background = None
    if args.background:
        picture = read_file(args.background.name, args.background)
        background = hfs.directory(".background", [picture])
        children.append(background)
    ds_store = hfs.file(".DS_Store", b"")
    children.append(ds_store)

    # The alias contains catalog node IDs, which only depend on the names
    hfs.assign_ids(root)
    width, height = window_size(args.geometry.size, background.children[0].data if background else None)
    x, y = args.geometry.position
    window = finder.Window(
        x=x,
        y=y,
        width=width,
        height=height,
        icon_size=args.icon_size,
        text_size=args.text_size,
        icons=dict(args.place),
    )
    alias = finder.alias(args.name, background, background.children[0]) if background else None
    ds_store.data = finder.ds_store(window, alias)
    return udif.build(hfs.build(root, epoch), "Apple_HFSX", udif.COMPRESSIONS[args.format], args.compression_preset)


def timestamp(args: argparse.Namespace) -> int:
    """:returns: ``--timestamp``, or ``$SOURCE_DATE_EPOCH``
    :raises InputError: if neither is set, or ``$SOURCE_DATE_EPOCH`` isn't an integer"""
    if args.timestamp is not None:
        return int(args.timestamp)
    value = os.environ.get("SOURCE_DATE_EPOCH")
    if value is None:
        raise InputError("pass --timestamp or set SOURCE_DATE_EPOCH")
    if not value.isdigit():
        raise InputError(f"SOURCE_DATE_EPOCH isn't a number of seconds: {value!r}")
    return int(value)


def sign(image: Path, identity: str, name: str) -> None:
    """Signs ``image`` with ``codesign``, with a secure timestamp unless signing ad hoc.

    The identifier is the volume name and the SHA-256 of the unsigned image. ``codesign``
    would derive it from the file name, so ad-hoc signatures would depend on it. The hash
    also states which unsigned image the signature was made for.

    :raises InputError: if ``codesign`` is missing or fails
    """
    codesign = shutil.which("codesign")
    if codesign is None:
        raise InputError("--sign needs codesign, which is only available on macOS")
    identifier = f"{name}-{hashlib.sha256(image.read_bytes()).hexdigest()}"
    timestamp = [] if identity == "-" else ["--timestamp"]
    command = [codesign, "--sign", identity, "--identifier", identifier, *timestamp, str(image)]
    if subprocess.run(command, check=False).returncode != 0:
        raise InputError(f"codesign failed for {image}")


def main() -> None:
    command_line = parser()
    args = command_line.parse_args()
    if args.unsign:
        if args.source or args.name or args.sign:
            command_line.error("--unsign only takes -o")
        try:
            args.output.write_bytes(udif.unsigned(args.unsign.read_bytes()))
        except ValueError as error:
            sys.exit(f"thatsalotofdmg: {args.unsign}: {error}")
        return
    if args.source is None or args.name is None:
        command_line.error("the following arguments are required: source, --name")
    try:
        image = build(args, timestamp(args))
        args.output.write_bytes(image)
        if args.sign:
            sign(args.output, args.sign, args.name)
    except (InputError, ValueError) as error:
        sys.exit(f"thatsalotofdmg: {error}")
