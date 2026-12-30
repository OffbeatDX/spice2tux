#!/usr/bin/env bash
# Check the built spice2tux-bin Arch package without installing it.
set -euo pipefail

cd "${1:-$(dirname "$0")}"
pkg=spice2tux-bin
version=$(awk '$1 == "pkgver" {print $3}' "$pkg/.SRCINFO")
id=io.github.offbeatdx.spice2tux
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

echo "Checking $pkg $version"
(cd "$pkg" && makepkg --printsrcinfo | diff -u .SRCINFO -)
archive=$(cd "$pkg" && makepkg --packagelist)
if [[ ! -f $archive ]]; then
    echo "Missing built package $archive (run makepkg inside $PWD/$pkg first)." >&2
    exit 1
fi

mkdir "$work/$pkg"
bsdtar -xf "$archive" -C "$work/$pkg" usr

(
    cd "$work/$pkg/usr"
    [[ $(bin/spice2tux --version) == "spice2tux $version" ]]
    [[ bin/spice2tux -ef lib/spice2tux/bin/spice2tux ]]
    [[ bin/spice2tux-pipewire -ef lib/spice2tux/runtime/bin/spice2tux-pipewire ]]

    desktop-file-validate "share/applications/$id.desktop"
    appstreamcli validate --no-net "share/metainfo/$id.metainfo.xml"
    grep -Fq "<release version=\"$version\"" "share/metainfo/$id.metainfo.xml"
    test -s "share/icons/hicolor/scalable/apps/$id.svg"
    [[ share/icons/hicolor/scalable/apps/spice2tux.svg -ef "share/icons/hicolor/scalable/apps/$id.svg" ]]
    for size in 16 22 24 32 48 64 128 256 512; do
        test -s "share/icons/hicolor/${size}x${size}/apps/$id.png"
        [[ "share/icons/hicolor/${size}x${size}/apps/spice2tux.png" -ef "share/icons/hicolor/${size}x${size}/apps/$id.png" ]]
    done
    test -s lib/spice2tux/assets/spice2tux.svg
    test -s lib/spice2tux/runtime/alsa.conf
    test -x lib/spice2tux/runtime/bin/spice2tux-encoder
    test -x lib/spice2tux/runtime/bin/spice2tux-camera
    test -s lib/spice2tux/runtime/lib/libspice2tux-pcsc-filter.so
    for dll in SpicePipeWireASIO.dll dsdmo.dll x32/dsdmo.dll d3d10warp.dll SpiceWMA.dll SpiceXIF.dll SpiceREC.dll SpiceTouch.dll SpicePacing.dll SpiceCamera.dll record/nvEncodeAPI64.dll; do
        test -s "lib/spice2tux/runtime/plugins/$dll"
    done
    test -s share/doc/spice2tux/README.md
    test -s share/doc/spice2tux/THIRD_PARTY_NOTICES.md
    test -s "share/licenses/$pkg/LICENSE"
    test -s "share/licenses/$pkg/THIRD_PARTY_NOTICES.md"

    # Verify bundled runtime discovery works with an empty user XDG_DATA_HOME.
    mkdir -p "$work/game/modules" "$work/game/prop" "$work/xdg"
    printf 'MZ' > "$work/game/spice64.exe"
    printf 'MZ' > "$work/game/modules/bm2dx.dll"
    printf 'MZ' > "$work/game/modules/libaio.dll"
    printf '<ea3><soft><model>LDJ</model><spec>D</spec></soft></ea3>\n' > "$work/game/prop/ea3-config.xml"
    report=$(XDG_DATA_HOME="$work/xdg" bin/spice2tux --game "$work/game" --check || true)
    grep -Fq "PipeWire ASIO bridge" <<< "$report"
    grep -Fq "dsdmo.dll (prefix-linked)" <<< "$report"
    grep -Fq "SpiceWMA.dll (auto -k SpiceWMA.dll)" <<< "$report"
)

echo "Arch package checks passed."
