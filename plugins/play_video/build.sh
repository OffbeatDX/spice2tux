#!/usr/bin/env bash
# Build standalone drop-in nvEncodeAPI64.dll (GPU encoder client + x264 + FFmpeg AAC/MP4 + generic MF IAT hooks)
# using a standard x86_64-w64-mingw32 toolchain on PATH and verified upstream tarballs.
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd)
build_dir=${1:-"${XDG_CACHE_HOME:-$HOME/.cache}/spice2tux-plugins"}
out_dir=${2:-"$script_dir/../../out/plugins/record"}
nvenc_root=${SPICE2X_SRC:-"$script_dir"}
jobs=${SPICE_BUILD_JOBS:-$(nproc)}
cross=${CROSS_PREFIX:-x86_64-w64-mingw32-}

for tool in "${cross}g++" nasm curl tar; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "Missing required tool: $tool" >&2
        exit 1
    fi
done

if [[ ! -f "$nvenc_root/external/nvenc/nvEncodeAPI.h" ]]; then
    echo "Missing external/nvenc/nvEncodeAPI.h under $nvenc_root" >&2
    exit 1
fi

x264_ver="0.165.3223+git20250910.0480cb0"
x264_tar="x264_${x264_ver}.orig.tar.xz"
x264_sha="de68ca43d0c6e09baeb86a38ed5cde86b0a84a21d6babcc569804201dc9df133"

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

fetch "$x264_tar" "$x264_sha" "https://deb.debian.org/debian/pool/main/x/x264/$x264_tar"
fetch "$ff_tar" "$ff_sha" "https://ffmpeg.org/releases/$ff_tar"

if [[ ! -f "x264-$x264_ver/configure" ]]; then
    tar -xf "packages/$x264_tar"
fi
(
    cd "x264-$x264_ver"
    if [[ ! -f config.mak ]]; then
        ./configure --host=x86_64-w64-mingw32 --cross-prefix="$cross" \
            --enable-static --disable-cli --disable-opencl --bit-depth=8 --chroma-format=420 \
            --disable-lavf --disable-ffms --disable-gpac --disable-lsmash
    fi
    make -j "$jobs"
)

if [[ ! -f "ffmpeg-rec-$ff_ver/configure" ]]; then
    mkdir -p "ffmpeg-rec-$ff_ver"
    tar -xf "packages/$ff_tar" --strip-components=1 -C "ffmpeg-rec-$ff_ver"
fi
(
    cd "ffmpeg-rec-$ff_ver"
    if [[ ! -f ffbuild/config.mak ]]; then
        ./configure --arch=x86_64 --target-os=mingw32 --enable-cross-compile \
            --cross-prefix="$cross" --disable-autodetect --disable-everything \
            --disable-network --disable-programs --disable-doc --disable-avdevice --disable-avfilter \
            --disable-debug --enable-small --enable-muxer=mp4 --enable-encoder=aac --enable-static \
            --disable-shared --enable-swscale --enable-swresample
    fi
    make -j "$jobs"
)

ff="$build_dir/ffmpeg-rec-$ff_ver"
x264="$build_dir/x264-$x264_ver"

"${cross}g++" -std=c++20 -D_WIN32_WINNT=0x0602 -O2 -Wall -Wextra -Werror -shared -static -s \
    -I"$nvenc_root" -I"$x264" -I"$ff" \
    "$script_dir/nvenc.cpp" "$script_dir/gpu_video.cpp" "$script_dir/aac.cpp" "$script_dir/mp4.cpp" "$script_dir/mf_hooks.cpp" \
    -o "$out_dir/nvEncodeAPI64.dll" \
    "$x264/libx264.a" "$ff/libswscale/libswscale.a" "$ff/libavformat/libavformat.a" \
    "$ff/libavcodec/libavcodec.a" "$ff/libswresample/libswresample.a" "$ff/libavutil/libavutil.a" \
    -lmfplat -lmf -lmfuuid -lole32 -luuid -lbcrypt -lws2_32 -latomic

echo "Built $out_dir/nvEncodeAPI64.dll"
