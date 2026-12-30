# Third-Party Notices

`spice2tux` is licensed under the GNU General Public License v3.0 (see [LICENSE](LICENSE)).

Prebuilt binary releases and plugin builds include or adapt the following third-party components:

## FFmpeg (`SpiceWMA.dll`, `record/nvEncodeAPI64.dll`, `spice2tux-encoder` and `spice2tux-camera`)
- **Upstream:** https://ffmpeg.org/
- **Version:** `8.1.4` (`ffmpeg-8.1.4.tar.xz`, SHA-256 `8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac`)
- **License:** LGPL-2.1-or-later (built without `--enable-gpl`; linked statically into GPLv3 binaries)
- **Changes:** `SpiceWMA.dll` is built with `plugins/wma_keysounds/wma-tail.patch`, a fix backported from FFmpeg's development branch.
- Matching source tarball is hosted under the [`third-party-sources`](https://github.com/OffbeatDX/spice2tux/releases/tag/third-party-sources) GitHub Release.

## x264 (`record/nvEncodeAPI64.dll`)
- **Upstream:** https://www.videolan.org/developers/x264.html
- **Version:** `0.165.3223+git20250910.0480cb0` (`x264_0.165.3223+git20250910.0480cb0.orig.tar.xz`, SHA-256 `de68ca43d0c6e09baeb86a38ed5cde86b0a84a21d6babcc569804201dc9df133`)
- **License:** GPL-2.0-or-later
- Matching source tarball is hosted under the [`third-party-sources`](https://github.com/OffbeatDX/spice2tux/releases/tag/third-party-sources) GitHub Release.

## nvencoder-amf (`plugins/play_video/nvenc.cpp`)
- **License:** MIT License
- `plugins/play_video/nvenc.cpp` adapts the NVENC function table shim from `nvencoder-amf`.

## NVIDIA Video Codec SDK Header (`plugins/play_video/external/nvenc/nvEncodeAPI.h`)
- **Copyright:** Copyright (c) 2010-2024 NVIDIA Corporation
- **License:** MIT License (see header notice inside `nvEncodeAPI.h`)

## nv-codec-headers (`spice2tux-encoder`)
- **Upstream:** https://github.com/FFmpeg/nv-codec-headers
- **Version:** `12.1.14.1` (`nv-codec-headers-12.1.14.1.tar.gz`, SHA-256 `043e46265517855f13bcb98b3a225b2761b2a83983b1645fa1d05876f1c3a781`)
- **License:** MIT License (NVIDIA's own libraries come with the driver and aren't included)

## libva (`spice2tux-encoder`)
- **Upstream:** https://github.com/intel/libva
- **License:** MIT License (dynamically linked against the host system's `libva.so.2` and `libva-drm.so.2`)

## PipeWire (`spice2tux-pipewire`)
- **Upstream:** https://pipewire.org/
- **License:** MIT License (dynamically linked against the host system's `libpipewire-0.3.so.0`)
