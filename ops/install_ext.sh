#!/usr/bin/env bash
# Firefox on this box is a snap, which is confined to $HOME and cannot read
# /mnt. Loading the add-on straight from the repo therefore fails. This copies
# the extension to a path the snap can actually see.
#
# Re-run after any edit to extension/, otherwise Firefox keeps loading the old
# copy and you debug a file that is not the one running.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../extension" && pwd)"
DST="$HOME/whatsapp-tap-extension"

# Never ship code that fails the read-only gate, even to a load directory.
"$(dirname "${BASH_SOURCE[0]}")/verify_readonly.sh"

mkdir -p "$DST"
cp -f "$SRC"/manifest.json "$SRC"/content.js "$SRC"/background.js "$DST"/
echo
echo "extension staged at: $DST"
echo "load it: Firefox -> about:debugging#/runtime/this-firefox -> Load Temporary Add-on"
echo "         -> pick $DST/manifest.json"
