#!/usr/bin/env bash
# Build spice2tux-encoder with a static FFmpeg that only has the NVENC and VA-API H.264 encoders. FFmpeg's library
# versions differ between distros, but libva.so.2 is the same everywhere, and NVIDIA's libraries load when needed.
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd)
build_dir=${1:-"${XDG_CACHE_HOME:-$HOME/.cache}/spice2tux-plugins"}
out_dir=${2:-"$script_dir/../out"}
jobs=${SPICE_BUILD_JOBS:-$(nproc)}
cc=${CC:-cc}

for tool in "$cc" curl make nasm pkg-config tar; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "Missing required tool: $tool" >&2
        exit 1
    fi
done
if ! pkg-config --exists libva libva-drm; then
    echo "Missing the libva development files (libva-dev, libva-devel or libva)" >&2
    exit 1
fi

ff_ver="8.1.4"
ff_tar="ffmpeg-${ff_ver}.tar.xz"
ff_sha="8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac"

nv_ver="12.1.14.1"
nv_tar="nv-codec-headers-${nv_ver}.tar.gz"
nv_sha="043e46265517855f13bcb98b3a225b2761b2a83983b1645fa1d05876f1c3a781"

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
fetch "$nv_tar" "$nv_sha" "https://github.com/FFmpeg/nv-codec-headers/releases/download/n${nv_ver}/$nv_tar"

nv="$build_dir/nv-codec-headers"
rm -rf "$nv"
mkdir -p "$nv/src"
tar -xf "packages/$nv_tar" --strip-components=1 -C "$nv/src"
make -s -C "$nv/src" PREFIX="$nv" install

ff="$build_dir/ffmpeg-enc-$ff_ver"
if [[ ! -f "$ff/configure" ]]; then
    mkdir -p "$ff"
    tar -xf "packages/$ff_tar" --strip-components=1 -C "$ff"
fi
(
    cd "$ff"
    if [[ ! -f ffbuild/config.mak ]]; then
        PKG_CONFIG_PATH="$nv/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}" ./configure --cc="$cc" \
            --disable-autodetect --disable-everything --disable-network --disable-programs --disable-doc \
            --disable-avdevice --disable-avfilter --disable-avformat --disable-swresample \
            --enable-swscale --disable-debug --enable-pic --enable-static --disable-shared \
            --enable-vaapi --enable-ffnvcodec --enable-nvenc \
            --enable-encoder=h264_vaapi --enable-encoder=h264_nvenc
        # FFmpeg skips encoders it can't build without failing.
        grep -q '^CONFIG_H264_VAAPI_ENCODER=yes' ffbuild/config.mak
        grep -q '^CONFIG_H264_NVENC_ENCODER=yes' ffbuild/config.mak
    fi
    make -j "$jobs"
)

"$cc" -std=gnu11 -O2 -Wall -Wextra -Werror -s -I"$script_dir" -isystem "$ff" \
    "$script_dir/encoder_daemon.c" -o "$out_dir/spice2tux-encoder" \
    "$ff/libavcodec/libavcodec.a" "$ff/libswscale/libswscale.a" "$ff/libavutil/libavutil.a" \
    $(pkg-config --libs libva-drm libva) -lm -ldl -pthread

echo "Built $out_dir/spice2tux-encoder"
