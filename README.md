# spice2x-linux

Run **beatmania IIDX**, **SOUND VOLTEX**, and **pop'n music** on Linux with **unmodified [spice2x](https://github.com/spice2x/spice2x.github.io)** — without polluting your Windows game folders.

### What it does for you
- **Low-latency PipeWire audio** out of the box (custom PipeWire ASIO bridge for IIDX, SDVX, and Pop'n — no JACK or WineASIO setup needed).
- **Working DirectSound FX & IIDX keysounds** under Wine (drop-in `dsdmo.dll` for IIDX Effector / SDVX FX, plus `SpiceWMA.dll` for clean WMAv2 keysounds).
- **Smooth 120 Hz display sync & rotation** on KDE Plasma (automatically switches your main monitor to 120 Hz and rotates portrait games during play, restoring your desktop on exit).
- **Optional 120 FPS IIDX Play Video recording** on AMD/Intel GPUs (`--software-recorder`).
- **Dual-boot friendly** — DXVK, DirectX June 2010, and Wine plugins live in `~/.local/share/spice2x-linux/` and are symlinked into isolated per-game Wine prefixes, keeping your game folder 100% Windows-clean.

---

## Quick Start (No Compiling Required)

### 1. Install system requirements
Install these once through your distro's package manager:
- **Wine** 10.1 or newer (64-bit)
- **Vulkan** drivers for your GPU
- **PipeWire** and **Python 3.10+**
- *(For IIDX BGA videos)* GStreamer plugins: `gst-plugins-good`, `gst-plugins-bad`, `gst-plugins-libav`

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
   *(If you have Steam installed, DirectX June 2010 DLLs for IIDX/SDVX are detected automatically. Otherwise pass `--dx-redist DIR` once.)*

### 3. Add `spice64.exe` and play
Put official `spice64.exe` (and `spicecfg.exe`) into your game folder just like on Windows, check your setup, and launch:

```bash
# Check that Wine, Vulkan, DXVK, PipeWire, and your card reader are detected
spice2x-linux --game /path/to/game --check

# Open SpiceCfg to bind your controller
spice2x-linux --game /path/to/game -- -cfg

# Launch!
spice2x-linux --game /path/to/game
```

> **Note:** For dynamic `-scard`, Wine HID buttons 11+, Pop'n `-popnwsub*`/panel pacing, and IIDX TDJ subscreen touch, use a `spice64.exe` build with the companion Wine compatibility patches (upstream PRs in progress).

---

## Recommended Launch Flags by Game

All standard Spice2x flags (`-scard`, `-url`, `-p`, `-ea`, etc.) pass straight through to `spice64.exe`:

| Game | Example command |
| --- | --- |
| **beatmania IIDX (Lightning)** | `spice2x-linux --game /path/to/iidx -iidxtdj -scard -scardflip` |
| **beatmania IIDX + Play Video** | `spice2x-linux --game /path/to/iidx --software-recorder -iidxtdj -scard -scardflip` |
| **SOUND VOLTEX (Portrait)** | `spice2x-linux --game /path/to/sdvx -scard -autoorientation 1` |
| **pop'n music High Cheers!!** | `spice2x-linux --game /path/to/popn -scard` |

### Useful options
- `--setup` — Opens a simple KDialog/Zenity menu to inspect checks and tune PipeWire/ASIO buffer sizes.
- `--gpu-profile standard|peak|auto` — Holds stable AMDGPU clocks during play (`standard` for lighter games, `peak` for heavy IIDX charts / Play Video, `auto` for default dynamic clocks).
- `--keep-refresh` — Stay on your desktop refresh rate instead of temporarily switching to 120 Hz on KDE.
- `--audio auto|pipewire|wineasio|wasapi` — Override the audio backend (default `auto` uses the built-in PipeWire ASIO bridge).
- `--wine-effects` / `--wine-keysounds` — Fall back to Wine's built-in `dsdmo.dll` or WMA decoder.
- `--fps` — Show the DXVK FPS overlay.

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

# Build all Wine DLL plugins (SpicePipeWireASIO, dsdmo, SpiceWMA, Play Video)
make plugins

# Install into ~/.local/share/spice2x-linux and ~/.local/bin/spice2x-linux
make install
```

Individual plugin targets: `make asio-dll`, `make dsdmo-dll`, `make wma-dll`, `make play-video-dll`.

</details>

## License

Licensed under GPLv3 (see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
