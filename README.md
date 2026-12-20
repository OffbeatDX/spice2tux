# spice2x-linux

Companion Linux runtime, PipeWire audio bridge, and optional Wine DLL plugins for **unmodified upstream [spice2x](https://github.com/spice2x/spice2x.github.io)**.

## Design goals (Windows + Linux coexistence)

* **One shared game folder for dual-boot Windows and Linux.** This project never overwrites `spice64.exe`, `d3d9.dll`, or `stubs/64/` inside your game directory. Keep stock upstream `spice64.exe` in the game folder; all Linux-only DLLs (DXVK, verified DirectX June 2010 libraries, stubs, optional plugins) live in `~/.local/share/spice2x-linux/runtime/` and are wired into the Wine prefix automatically.
* **No hidden overrides or prefix hijacking.** Respects `$WINEPREFIX`, `$SPICE2X_WINE`, your `prop/ea3-config.xml` service URL, real touchscreens, and `spicetools.xml` preferences.
* **Works with unmodified `spice2x`.** Talks to stock `spice64.exe` via standard Spice2x flags (`-iidxasio`, `-sdvxasio`, `-asioconvert`, `-popnwsubsize`, etc.).
* **Distro-agnostic PC/SC.** Uses your system `pcscd` socket so *any* PC/SC smart card reader (ACR122U, ACR1252U, Sony PaSoRi, etc.) works without bundling Arch binaries or `bwrap` sandboxes.

## Quick start

```bash
# Build native PipeWire bridge and run tests
make all test

# Inspect setup for a game folder (read-only)
./bin/spice2x-linux --game /path/to/game --check

# Configure inputs/options
./bin/spice2x-linux --game /path/to/game -- -cfg

# Launch
./bin/spice2x-linux --game /path/to/game
```

## Runtime layout (`~/.local/share/spice2x-linux/runtime/`)

Place optional Linux-side libraries here instead of inside your Windows game folder:

```text
~/.local/share/spice2x-linux/runtime/
├── bin/
│   └── spice2x-pipewire           # Built by `make pipewire`
├── dxvk/
│   └── d3d9.dll                   # 64-bit DXVK D3D9 (symlinked into prefix system32)
├── directx/                       # Auto-cached verified d3dx9_43.dll & d3dcompiler_43.dll
├── stubs64/                       # Optional nvcuda/nvcuvid/nvEncodeAPI64 stubs for Radeon
└── plugins/
    ├── SpicePipeWireASIO.dll      # Built by `make asio-dll` (requires mingw-w64)
    ├── dsdmo.dll                  # Built by `make dsdmo-dll` (drop-in DirectSound FX DMOs)
    ├── SpiceWMA.dll               # Built by `make wma-dll` (optional IIDX WMAv2 decoder)
    └── record/
        └── nvEncodeAPI64.dll      # Built by `make play-video-dll` (optional IIDX Play Video)
```

## Smart card readers (`-scard`) on Linux

No special wrapper or bundled `libccid.so` is required when using `spice2x` with dynamic `winscard.dll` support:

1. Install your distro's `pcsc-lite` and `ccid` packages and enable the socket:
   ```bash
   sudo systemctl enable --now pcscd.socket
   ```
2. If you use an **ACR122U** (`072f:2200`), blacklist the conflicting kernel driver once:
   ```bash
   printf 'blacklist pn533_usb\nblacklist pn533\nblacklist nfc\n' | sudo tee /etc/modprobe.d/blacklist-acr122u.conf
   ```
3. Run `./bin/spice2x-linux --game /path/to/game --check` to verify your reader appears under `PC/SC readers`, then pass `-scard`.

## Audio backends (`--audio`)

| Mode | Behavior |
| --- | --- |
| `--audio auto` (default) | Uses `Spice2x PipeWire` ASIO bridge if built (`spice2x-pipewire` + `SpicePipeWireASIO.dll`) for ASIO titles, otherwise shared WASAPI via PipeWire ALSA. |
| `--audio pipewire` | Uses `Spice2x PipeWire` for any game (via `-iidxasio`, `-sdvxasio`, or `-asioconvert`). |
| `--audio wineasio` | Selects `WineASIO` (via PipeWire-JACK) for any ASIO title. |
| `--audio wasapi` | Uses Wine shared WASAPI (`-wasapishared`) through PipeWire ALSA. |

## Optional Wine DLL plugins

* **PipeWire ASIO COM driver (`audio/asio_dll.cpp`)**: Implements standard `DllRegisterServer`/`DllUnregisterServer` (`regsvr32`) so registration is idempotent and recovers cleanly after crashes or lingering `wineserver` sessions. Works at 44.1 kHz or 48 kHz for any game.
* **IIDX Play Video (`plugins/play_video/`)**: Drop-in x264 + FFmpeg AAC/MP4 `nvEncodeAPI64.dll` using generic Media Foundation IAT hooks (`MFStartup`, `MFTEnumEx`, `MFCreateMPEG4MediaSink`) instead of hardcoded per-build DLL offsets. Opt-in via `--software-recorder`.
* **DirectSound FX DMOs (`plugins/dsdmo/`)**: Standalone drop-in `dsdmo.dll` COM server implementing all 9 `GUID_DSFX_STANDARD_*` effects (ParamEq, Compressor, Gargle, Chorus, Flanger, Echo, Distortion, WavesReverb, I3DL2Reverb) where Wine's built-in `dsdmo.dll` returns `E_NOTIMPL`. Symlinked into prefix `system32` with `dsdmo=n,b` (opt out with `--wine-effects`).
* **IIDX WMAv2 keysounds (`plugins/wma_keysounds/`)**: Standalone memory-backed ASF/WMAv2 decoder DLL built against verified upstream FFmpeg, auto-injected via `-k SpiceWMA.dll`.

## License

Licensed under GPLv3 (see `LICENSE`). `plugins/play_video/nvenc.cpp` adapts MIT-licensed `nvencoder-amf`.
