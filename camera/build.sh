#!/usr/bin/env bash
# Build spice2tux-camera with a static FFmpeg that only has the MJPEG decoder and swscale.
# That avoids distro-specific libjpeg/FFmpeg ABI differences and handles UVC MJPEG frames
# without Huffman tables cleanly.
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd)
build_dir=${1:-"${XDG_CACHE_HOME:-$HOME/.cache}/spice2tux-plugins"}
out_dir=${2:-"$script_dir/../out"}
jobs=${SPICE_BUILD_JOBS:-$(nproc)}
cc=${CC:-cc}

for tool in "$cc" curl make nasm tar; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "Missing required tool: $tool" >&2
        exit 1
    fi
done

ff_ver="8.1.4"
ff_tar="ffmpeg-${ff_ver}.tar.xz"
ff_sha="8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac"

mkdir -p "$build_dir/packages" "$out_dir"
out_dir=$(cd "$out_dir" && pwd)
cd "$build_dir"
build_dir=$PWD

fetch() {
    local file="packages/$1" sha="$2" url="$3"
    if [[ ! -f "$file" ]]; then
        curl -fsSL --retry 2 "$url" -o "$file.part"
        echo "$sha  $file.part" | sha256sum -c -
        mv "$file.part" "$file"
    fi
    echo "$sha  $file" | sha256sum -c -
}

fetch "$ff_tar" "$ff_sha" "https://ffmpeg.org/releases/$ff_tar"

ff="$build_dir/ffmpeg-cam-$ff_ver"
if [[ ! -f "$ff/configure" ]]; then
    mkdir -p "$ff"
    tar -xf "packages/$ff_tar" --strip-components=1 -C "$ff"
fi
(
    cd "$ff"
    if [[ ! -f ffbuild/config.mak ]]; then
        ./configure --cc="$cc" \
            --disable-autodetect --disable-everything --disable-network --disable-programs --disable-doc \
            --disable-avdevice --disable-avfilter --disable-avformat --disable-swresample \
            --enable-decoder=mjpeg --enable-swscale --disable-debug --enable-pic \
            --enable-static --disable-shared
        grep -q '^CONFIG_MJPEG_DECODER=yes' ffbuild/config.mak
    fi
    make -j "$jobs"
)

# Ubuntu, which builds the releases, always has these checks on. Match it, so tests here catch what they catch.
"$cc" -std=gnu11 -O2 -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=3 -Wall -Wextra -Werror -s -I"$script_dir" -isystem "$ff" \
    "$script_dir/camera_daemon.c" -o "$out_dir/spice2tux-camera" \
    "$ff/libavcodec/libavcodec.a" "$ff/libswscale/libswscale.a" "$ff/libavutil/libavutil.a" \
    -lm -pthread

echo "Built $out_dir/spice2tux-camera"
