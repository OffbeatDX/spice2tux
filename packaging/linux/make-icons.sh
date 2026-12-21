#!/usr/bin/env bash
# Render hicolor PNG icons from assets/spice2tux.svg into packaging/linux/icons/hicolor/.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
svg="$root/assets/spice2tux.svg"
id="io.github.offbeatdx.spice2tux"

rm -rf "$here/icons/hicolor"
for size in 16 22 24 32 48 64 128 256 512; do
    out="$here/icons/hicolor/${size}x${size}/apps"
    mkdir -p "$out"
    rsvg-convert -w "$size" -h "$size" "$svg" -o "$out/$id.png"
done
