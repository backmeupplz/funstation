#!/bin/bash
# Downloads the N64 core into <dir> for <user>, unless it's there already: get-core.sh <dir> <user>
# A script of its own, so that set -e holds: bash ignores it in anything followed by ||, and setup.sh goes on without N64.
set -euo pipefail
so=mupen64plus_next_libretro.so
sum=${CORE_SHA256:-d715cce38ce3dff8b3bd3569106a419272fda305dc9955782eed25b6eade7827}
[ ! -e "$1/$so" ] || exit 0
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL -o "$tmp/core.zip" "https://buildbot.libretro.com/nightly/linux/aarch64/latest/$so.zip"
python3 -I -m zipfile -e "$tmp/core.zip" "$tmp"
echo "$sum  $tmp/$so" | sha256sum -c --quiet
install -m644 -o "$2" -g "$2" "$tmp/$so" "$1/"
