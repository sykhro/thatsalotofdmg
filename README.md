# thatsalotofdmg

Writes macOS disk images that are reproducible byte for byte on any operating system.

> [!NOTE]
> Not supported: case-insensitive volumes, hard links, other compression formats, and more than
> about a hundred icon positions. Extended attributes, which include resource forks and Finder
> info, stop the build with an error. The only exception is `com.apple.provenance`, which macOS
> adds to files written by many processes; it is dropped.

## Usage

```
usage: thatsalotofdmg [-h] -o OUTPUT [--name NAME] [--format {UDZO,ULMO}]
                      [--compression-preset PRESET] [--sign IDENTITY] [--unsign IMAGE]
                      [--timestamp SECONDS] [--volume-icon ICNS] [--background PICTURE]
                      [--geometry [WxH][+X+Y]] [--icon-size POINTS] [--text-size POINTS]
                      [--link NAME=TARGET] [--file [NAME=]PATH] [--place NAME=X,Y]
                      [source]

Byte-for-byte reproducible macOS disk images.

positional arguments:
  source                folder whose contents become the root of the volume

options:
  -h, --help            show this help message and exit
  -o, --output OUTPUT   disk image to write
  --name NAME           volume name (required to build an image)
  --format {UDZO,ULMO}  UDZO compresses with zlib (default), ULMO with LZMA: smaller, slower to
                        read, needs macOS 10.15
  --compression-preset PRESET
                        compression preset: 1-9 for UDZO (default 6), 0-9 for ULMO (default 3)
  --sign IDENTITY       sign the image with codesign and a secure timestamp, such as 'Developer ID
                        Application: Name (TEAMID)', or '-' to sign ad hoc (macOS only)
  --unsign IMAGE        instead of building an image, write IMAGE without its code signature, to
                        compare a signed image with an unsigned build
  --timestamp SECONDS   Unix time for all dates in the volume (default: $SOURCE_DATE_EPOCH)
  --volume-icon ICNS    volume icon
  --background PICTURE  window background, PNG or TIFF
  --geometry [WxH][+X+Y]
                        window size and position on screen in points, such as 700x400+100+100.
                        Without a size, the window has the size of the background, or 640x400
                        without one. Careful: Finder shows its status and path bars if the user
                        has enabled them, whatever the image says, and they cover the bottom of
                        the window. Keep icons and labels away from the bottom edge.
  --icon-size POINTS    icon size (default 128)
  --text-size POINTS    label size (default 12)
  --link NAME=TARGET    add a symlink to the root of the volume; NAME ends at the first '='
  --file [NAME=]PATH    add a file to the root of the volume, as NAME or under its own name; NAME
                        ends at the first '='
  --place NAME=X,Y      position of the icon of an item at the root, in points from the top left
                        corner of the window to the center of the icon; NAME ends at the last '=',
                        so it may contain '=' and ','
```

### Example

```sh
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) uvx --from git+https://github.com/sykhro/thatsalotofdmg thatsalotofdmg \
  dist/ -o MyApp.dmg --name MyApp \
  --volume-icon MyApp.app/Contents/Resources/icon.icns \
  --background background.png --geometry +400+400 --icon-size 80 \
  --link Applications=/Applications \
  --place MyApp.app=180,170 --place Applications=520,170
```

On macOS and Linux, source and added-file paths (`--file`, `--volume-icon`, `--background`)
cannot contain symbolic links. Symlinks inside the source folder are stored as links; their targets
are not copied into the image. The macOS system aliases `/var`, `/tmp`, and `/etc` are accepted.

`example/build.sh` builds a small example image. The Example workflow builds it on macOS and Linux
and checks that both images are identical.

## Output

- A read-only HFSX volume. Each file is contiguous. All dates are
  `SOURCE_DATE_EPOCH`, owner and group are 99 ("unknown"), and the volume UUID is a hash of the
  contents.
- A UDIF image without a partition map, the same layout as from `hdiutil create -layout NONE`.
  The chunks are compressed with zlib (UDZO), or with `--format ULMO` with LZMA: about 20%
  smaller, but six times slower to read, and it needs macOS 10.15.
- The Finder window: position and size, icon size and positions, volume icon, and a background
  picture referenced by an alias.

## Development

```sh
uv run pytest
uv run mypy
uv run ruff check
uv run ruff format --check
uv run xenon --max-absolute B --max-modules A --max-average A src tests
uv run pylint src tests
```

The tests that use `hdiutil`, `fsck_hfs`, mounting or macOS's alias resolution only run on macOS.
