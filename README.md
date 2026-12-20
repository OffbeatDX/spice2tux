# spice2x-linux

Run **spice2x games** on Linux with **unmodified [spice2x](https://github.com/spice2x/spice2x.github.io)** — without polluting your Windows game folders.

### What it does for you
- **Low-latency PipeWire audio** out of the box (built-in PipeWire ASIO bridge for ASIO and exclusive-WASAPI spice2x games — no JACK or WineASIO setup needed).
- **Working DirectSound FX & WMAv2 audio decoding** under Wine (drop-in `dsdmo.dll` and `SpiceWMA.dll` plugins).
- **Smooth 120 Hz display sync & portrait rotation** on KDE Plasma (automatically switches your main monitor to 120 Hz and rotates portrait games during play, restoring your desktop on exit).
- **Optional software video recording** on AMD/Intel GPUs (`--software-recorder`).
- **Dual-boot friendly** — DXVK, DirectX June 2010, and Wine plugins live in `~/.local/share/spice2x-linux/` and are symlinked into isolated per-game Wine prefixes, keeping your game folders 100% Windows-clean.

---

## Quick Start (No Compiling Required)

### 1. Install system requirements
Install these once through your distro's package manager:
- **Wine** 10.1 or newer (64-bit)
- **Vulkan** drivers for your GPU
- **PipeWire** and **Python 3.10+**
- *(For in-game H.264 video playback)* GStreamer plugins: `gst-plugins-good`, `gst-plugins-bad`, `gst-plugins-libav`

### 2. Download & install `spice2x-linux`
1. Download the latest `spice2x-linux-*-linux-x86_64.tar.gz` from the **[Releases](../../releases)** page.
2. Extract it and run the installer:
   ```bash
   tar -xf spice2x-linux-*-linux-x86_64.tar.gz
   cd spice2x-linux-*
   ./install.sh
   ```
3. Download a 64-bit **DXVK** `d3d9.dll` (from [DXVK releases](https://github.com/doitsujin/dxvk/releases)) and place it at:
   ```text
   ~/.local/share/spice2x-linux/runtime/dxvk/d3d9.dll
   ```
   *(If you have Steam installed, DirectX June 2010 DLLs are detected automatically. Otherwise pass `--dx-redist DIR` once.)*

### 3. Add `spice64.exe` and play
Put official `spice64.exe` (and `spicecfg.exe`) into your game folder just like on Windows, verify your setup, and launch:

```bash
# Check that Wine, Vulkan, DXVK, PipeWire, and your card reader are detected
spice2x-linux --game /path/to/game --check

# Open SpiceCfg to bind your controller
spice2x-linux --game /path/to/game -- -cfg

# Launch (pass any normal spice2x flags after your Linux options)
spice2x-linux --game /path/to/game [your spice2x flags]
```

> **Note:** For dynamic `-scard`, Wine HID buttons 11+, and windowed subscreen/touch improvements under Wine, use a `spice64.exe` build with the companion Wine compatibility patches (upstream PRs in progress).

---

## Useful Options

These are `spice2x-linux`'s own Linux options (any standard spice2x flags like `-scard`, `-url`, `-p`, `-ea`, `-autoorientation`, etc. pass straight through to `spice64.exe`):

- `--setup` — Opens a KDialog/Zenity menu to inspect checks and tune PipeWire/ASIO buffer sizes.
- `--gpu-profile standard|peak|auto` — Holds stable AMDGPU clocks during play (`standard` for lighter titles, `peak` for heavier workloads / recording, `auto` for default dynamic clocks).
- `--software-recorder` — Enables the standalone x264/FFmpeg software NVENC shim for supported recording features on non-NVIDIA GPUs.
- `--keep-refresh` — Stay on your desktop refresh rate instead of temporarily switching to 120 Hz on KDE.
- `--audio auto|pipewire|wineasio|wasapi` — Override the audio backend (default `auto` uses the built-in PipeWire ASIO bridge).
- `--wine-effects` / `--wine-keysounds` — Fall back to Wine's built-in `dsdmo.dll` or WMA decoder.
- `--fps` — Show the DXVK FPS overlay.
- `--version` — Print the installed `spice2x-linux` version (`YYYY.M.D.count`).

---

## Smart Card Readers (`-scard`)

`spice2x-linux` uses your distro's standard `pcscd` service, so any PC/SC reader (ACR122U, ACR1252U, Sony PaSoRi, etc.) works cleanly:

1. Install `pcsclite` and `ccid`, then enable the socket:
   ```bash
   sudo systemctl enable --now pcscd.socket
   ```
2. **ACR122U users only:** blacklist the conflicting kernel NFC driver once:
   ```bash
   printf 'blacklist pn533\nblacklist pn533_usb\nblacklist nfc\n' | sudo tee /etc/modprobe.d/blacklist-pn533.conf
   sudo modprobe -r pn533_usb pn533 nfc
   ```
3. Confirm your reader shows up under `PC/SC readers` with `spice2x-linux --game /path/to/game --check`.

---

<details>
<summary><strong>Building from source (developers & packagers)</strong></summary>

Requirements: `gcc`/`g++`, `make`, `pkg-config`, `libpipewire-0.3-dev`, `python3`, and (for the Windows DLL plugins) `x86_64-w64-mingw32-g++` (POSIX threads), `nasm`, `curl`, `tar`.

```bash
# Build native PipeWire daemon and run unit tests
make pipewire test

# Build all Wine DLL plugins (SpicePipeWireASIO, dsdmo, SpiceWMA, software recorder)
make plugins

# Install into ~/.local/share/spice2x-linux and ~/.local/bin/spice2x-linux
make install
```

Individual plugin targets: `make asio-dll`, `make dsdmo-dll`, `make wma-dll`, `make play-video-dll`.

</details>

## License

Licensed under GPLv3 (see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
