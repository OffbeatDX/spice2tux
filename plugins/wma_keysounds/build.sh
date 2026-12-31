#!/usr/bin/env bash
# Build standalone SpiceWMA.dll using a standard x86_64-w64-mingw32 toolchain
# on PATH (or $MINGW_PREFIX) and a verified upstream FFmpeg source tarball.
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd)
build_dir=${1:-"${XDG_CACHE_HOME:-$HOME/.cache}/spice2tux-plugins"}
out_dir=${2:-"$script_dir/../../out/plugins"}
jobs=${SPICE_BUILD_JOBS:-$(nproc)}
cross=${CROSS_PREFIX:-x86_64-w64-mingw32-}

if ! command -v "${cross}g++" >/dev/null 2>&1; then
    echo "Missing ${cross}g++ on PATH. Install mingw-w64-gcc first." >&2
    exit 1
fi

if ! command -v patch >/dev/null 2>&1; then
    echo "Missing patch on PATH. Install it first." >&2
    exit 1
fi

ver=8.1.4
archive="ffmpeg-$ver.tar.xz"
sha256="8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac"

mkdir -p "$build_dir/packages" "$out_dir"
out_dir=$(cd "$out_dir" && pwd)
cd "$build_dir"
build_dir=$PWD

if [[ ! -f "packages/$archive" ]]; then
    curl -fsSL --retry 2 "https://ffmpeg.org/releases/$archive" -o "packages/$archive.part"
    echo "$sha256  packages/$archive.part" | sha256sum -c -
    mv "packages/$archive.part" "packages/$archive"
fi
echo "$sha256  packages/$archive" | sha256sum -c -

# A changed patch gets a source folder of its own.
patch="$script_dir/wma-tail.patch"
src="ffmpeg-wma-$ver-$(sha256sum "$patch" | cut -c1-8)"
if [[ ! -f "$src/configure" ]]; then
    rm -rf "$src.part"
    mkdir -p "$src.part"
    tar -xf "packages/$archive" --strip-components=1 -C "$src.part"
    patch -d "$src.part" -p1 --no-backup-if-mismatch < "$patch"
    mv "$src.part" "$src"
fi

(
    cd "$src"
    if [[ ! -f ffbuild/config.mak || "$script_dir/build.sh" -nt ffbuild/config.mak ]]; then
        ./configure --arch=x86_64 --target-os=mingw32 --enable-cross-compile \
            --cross-prefix="$cross" --disable-x86asm --disable-autodetect \
            --disable-everything --disable-network --disable-programs --disable-doc \
            --disable-avdevice --disable-avfilter --disable-swscale --disable-debug \
            --enable-small --enable-demuxer=asf --enable-decoder=wmav2 \
            --enable-static --disable-shared
    fi
    make -j "$jobs"
)

ff="$build_dir/$src"
"${cross}g++" -std=c++20 -O2 -Wall -Wextra -Werror -shared -static -s -I"$ff" \
    "$script_dir/wma_decode.cpp" -o "$out_dir/SpiceWMA.dll" \
    "$ff/libavformat/libavformat.a" "$ff/libavcodec/libavcodec.a" \
    "$ff/libswresample/libswresample.a" "$ff/libavutil/libavutil.a" \
    -lmfplat -lshlwapi -lole32 -luuid -luser32 -lbcrypt -latomic

echo "Built $out_dir/SpiceWMA.dll"
