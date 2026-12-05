#!/bin/sh
# Builds example/MyApp.dmg, or the path given as the first argument. Further
# arguments go to thatsalotofdmg, such as --format ULMO.
# All dates in the image are the time of the last commit.
set -eu
output="${1:-MyApp.dmg}"
[ $# -gt 0 ] && shift
cd "$(dirname "$0")"
uv run --project .. thatsalotofdmg contents -o "$output" --name MyApp \
  --timestamp "$(git log -1 --format=%ct)" \
  --background background.png --icon-size 96 \
  --link Applications=/Applications \
  --place MyApp.app=160,170 --place Applications=480,170 "$@"
