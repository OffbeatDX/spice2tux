# Spice2Tux (`spice2tux`)

Run **spice2x games** on Linux with **unmodified [spice2x](https://github.com/spice2x/spice2x.github.io)** — without polluting your Windows game folders.

### What it does for you
- **Desktop launcher & shortcuts** — Manage your games, tune settings in plain English, open `spicecfg` for controls, patches and options, and create desktop or Steam shortcuts without touching a terminal.
- **Zero-hassle runtime setup** — Auto-discovers Wine 10.1+ / Proton / Lutris runners and existing DXVK/DirectX caches, with one-click `--install-dxvk` and SHA-256-verified `--install-directx`.
- **Low-latency PipeWire audio** out of the box (built-in PipeWire ASIO bridge for ASIO and exclusive-WASAPI spice2x games — no JACK or WineASIO setup needed).
- **Working DirectSound FX & WMAv2 audio decoding** under Wine (drop-in `dsdmo.dll` and `SpiceWMA.dll` plugins).
- **Smooth 120 Hz display sync & portrait rotation** across KDE Plasma, Hyprland, wlroots, GNOME (`gdctl`), and X11 (restoring your desktop automatically on exit).
- **A warning when IIDX runs in the wrong mode**, such as when a game update turns off your Force TDJ Mode patch, and how to fix it.
- **Optional software video recording** on AMD/Intel GPUs (`--software-recorder`).
- **Dual-boot friendly** — DXVK, DirectX June 2010, configs, and Wine plugins live in `~/.local/share/spice2tux/` and are symlinked into isolated per-game Wine prefixes, keeping your game folders 100% Windows-clean.

---

## Quick Start (No Compiling Required)

### 1. Install system requirements
Install these once through your distro's package manager:
- **Wine** 10.1 or newer, 64-bit *(or an existing Steam Proton / Lutris Wine 10.1+ runner)*. 32-bit games also need Wine's 32-bit support, which some distros package separately (`wine32` on Debian and Ubuntu).
- **Vulkan** drivers for your GPU
- **PipeWire** and **Python 3.10+**
- *(To match the refresh rate or rotate the screen)* `kscreen-doctor` on KDE Plasma, `wlr-randr` on Sway and similar, `gdctl` on GNOME (rotation only) or `xrandr` on X11. Hyprland needs nothing extra.
- *(For in-game H.264 video playback)* GStreamer plugins: `gst-plugins-good`, `gst-plugins-bad`, `gst-plugins-libav`

The launcher checks these for each game and gives you the install command for most missing packages on Arch, Debian/Ubuntu, Fedora, openSUSE and Void.

### 2. Install `spice2tux`
- **Arch Linux (AUR):** install [`spice2tux-bin`](https://aur.archlinux.org/packages/spice2tux-bin) from the AUR.
- **Other distros (tarball):**
  1. Download the latest `spice2tux-*-linux-x86_64.tar.gz` from the **[Releases](../../releases)** page.
  2. Extract it and run the installer:
     ```bash
     tar -xf spice2tux-*-linux-x86_64.tar.gz
     cd spice2tux-*
     ./install.sh
     ```
  3. Open **Spice2Tux** from your desktop application menu (or run `spice2tux` in a terminal).

### 3. Add `spice64.exe` and play
In the **Spice2Tux** launcher:

1. Click **Add Game** and select your game folder.
2. Click **Install spice2x** if the folder doesn't have it yet, and choose the stable version or the pre-release. This adds official `spice64.exe` (`spice.exe` for 32-bit games) and `spicecfg.exe` to the game folder, plus any NVIDIA stubs the game needs to the Linux runtime.
3. Install **DXVK** and **DirectX June 2010** if prompted. 64-bit IIDX, SDVX and NOSTALGIA need both, 64-bit pop'n, Chase Chase Jokers and DANCERUSH need DXVK, and 64-bit DDR needs DirectX if its `com` folder still has the 32-bit sound engine.
4. Click **Configure** to open spicecfg, then hit **Play**.

Or do it all in a terminal:
```bash
# Finds the game, installs what it needs, and helps with settings, controls and shortcuts
spice2tux setup /path/to/game

# Play (you can add any spice2x flags)
spice2tux play iidx
```

---

## Terminal Commands

You can do everything without the launcher window. Run `spice2tux help` for the full list and `spice2tux help COMMAND` for details.

| Command | What it does |
| --- | --- |
| `spice2tux setup [GAME]` | Adds a game and sets it up step by step. Run it again any time. `--yes` accepts the defaults without asking, for scripts. |
| `spice2tux play [GAME]` | Starts a game. Extra options and spice2x flags apply to this launch only. |
| `spice2tux configure [GAME]` | Opens spicecfg for controls, card readers and patches. |
| `spice2tux settings [GAME] [NAME=VALUE...]` | Shows or changes a game's settings, such as `fps=on`, `audio-preset=low` or `flags="-scard -ea"`. `NAME=default` undoes a change. |
| `spice2tux list` / `add` / `remove` | Manages your library. Removing a game keeps its files and settings. |
| `spice2tux check [GAME]` | Checks that a game has everything it needs, and shows how to fix what's missing. |
| `spice2tux install COMPONENT...` | Downloads `spice2x` (into a game folder), `dxvk`, `directx` or `nvidia-stubs`. |
| `spice2tux wine` | Shows the Wine and Proton versions you can use. |
| `spice2tux shortcut [GAME]` | Adds a game to your applications menu, or to Steam with `--steam`. |
| `spice2tux log [GAME]` / `report [GAME]` | Prints the last launch's log, or a report to share when asking for help. |
| `spice2tux fix-card-reader` | Fixes card reader drivers. |
| `spice2tux uninstall` | Removes Spice2Tux. See [Uninstalling](#uninstalling). |

`GAME` is the folder name, library name or code of a saved game, or part of its name. A path works too. You can leave it out inside a game folder, or if you only have one game.

---

## Useful Options

These flags work without a command, as in `spice2tux --game /path/to/game --check`. Shortcuts and Steam entries use them. The ones that change how a game runs, such as `--fps`, also work with `spice2tux play`. `spice2tux help flags` lists them all.

Any standard spice2x flags like `-scard`, `-url`, `-p`, `-ea`, `-iidxtdj` and `-autoorientation` pass straight through to `spice64.exe`.

- `--gui` — Opens the desktop launcher (also the default when running `spice2tux` with no arguments on a desktop).
- `--save-config` / `--add-game` / `--list-games` — Persist per-game options & spice2x flags or manage your saved game library.
- `--wine NAME` / `--list-wine` — Choose the Wine or Proton version a game uses. `--list-wine` shows what's installed: system Wine, WineHQ, Proton, and versions from Steam, Lutris, Heroic and Bottles. `--wine` takes a name from that list or the path to a `wine` program. Add `--save-config` to keep the choice, and use `--wine auto` to undo it. Automatic uses your system Wine if it's 10.1 or later, or else the newest version found. In the launcher, it's under **Advanced & Troubleshooting**.
- `--wine-prefix DIR` — Use your own Wine prefix for a game. `DIR` is the folder that contains `drive_c` (for Proton, that's `pfx`), or an empty folder to start a new one. Add `--save-config` to keep the choice, and use `--wine-prefix auto` to undo it.
  - Settings and key bindings from spicecfg are stored in the prefix, so they don't follow you to another one.
  - Spice2Tux changes the prefix you choose. It links DLLs into `system32` (or `syswow64` for 32-bit games), renames any it replaces to `.wine-orig`, and sets a few Wine options.
  - An existing prefix keeps its own graphics and audio driver settings.
- `--install-spice2x` — Download official spice2x into the `--game` folder and check it against GitHub's SHA-256. Add `--spice2x-channel stable|prerelease` to choose a version. The default is the newest stable version that supports Wine, or the pre-release until there is one.
- `--install-nvidia-stubs` — Download spice2x's NVIDIA stub DLLs into `~/.local/share/spice2tux/runtime/stubs64/`. Some games, such as SDVX and recent IIDX versions, can't start without them on any graphics card, NVIDIA included, because Wine doesn't provide these DLLs. `--check` tells you if your game needs them.
- `--install-dxvk` / `--install-directx` — Download DXVK or the DirectX June 2010 libraries for 64-bit and 32-bit games, check their SHA-256, and put them in `~/.local/share/spice2tux/runtime/`.
- `--create-shortcut` / `--add-to-steam` — Create a desktop app-menu shortcut or add a game to Steam (exit Steam first).
- `--diagnostics` — Print a path-sanitized support report (OS, setup checks, recent log).
- `--fix-card-reader` — Enable `pcscd.socket` and resolve ACR122U `pn533_usb` driver conflicts.
- `--audio-preset low|balanced|safe` — Choose PipeWire/ASIO buffer presets (`32f`, `64f`, `128f`).
- `--gpu-profile standard|peak|auto` — Hold stable AMDGPU clocks during play.
- `--software-recorder` — Enable the standalone x264/FFmpeg software NVENC shim for IIDX recording on non-NVIDIA GPUs.
- **Windowed or full screen:** games run in full screen unless you turn on **Windowed Mode** in spicecfg or add `-w`, just like spice2x on Windows. For SDVX, IIDX, pop'n, DDR and DANCERUSH, the window fills the screen without a border unless you set its size, position or border yourself. In full screen, most games minimize when you switch away with Alt+Tab, and DDR and DANCERUSH may not come back. Use Windowed Mode if you switch between windows a lot.
- `--main-refresh auto|60|120` — The refresh rate your game expects. Automatic uses 120 Hz for recent SDVX and pop'n and for IIDX in TDJ mode, 60 Hz for DDR, NOSTALGIA and other IIDX setups, and leaves other games alone. Choose `60` if you use a 60 Hz patch.
- `--sub-refresh keep|60|120` — Set the subscreen monitor's refresh rate during play.
- **Subscreen on one monitor:** IIDX in TDJ mode and recent pop'n show the subscreen as an overlay inside the game. Open or close it with spice2x's **Toggle Sub Screen** key, Page Up by default. To get a separate window instead, set its size or position in spicecfg. SDVX puts its subscreen beside the game, or in the same overlay in full screen.
- **Touch on two monitors:** touching the subscreen works in a window and in full screen for IIDX (TDJ), SDVX and pop'n.
- `--keep-refresh` — Leave your monitors at their desktop refresh rate and only limit the game's frame rate.
- `--audio auto|pipewire|wineasio|wasapi` — Override the audio backend (default `auto` uses the built-in PipeWire ASIO bridge).
- `--wine-effects` / `--wine-keysounds` — Fall back to Wine's built-in `dsdmo.dll` or WMA decoder.
- `--fps` — Show the DXVK FPS overlay.
- `--version` — Print the installed `spice2tux` version (`YYYY.M.D.count`).

---

## Smart Card Readers (`-scard`)

`spice2tux` uses your distro's standard `pcscd` service, so any PC/SC reader (ACR122U, ACR1252U, Sony PaSoRi, etc.) works cleanly:

1. Install `pcsclite` and `ccid` (plus `acsccid` on Arch / `libacsccid1` on Debian & Ubuntu / `pcsc-lite-acsccid` on Fedora for ACS ACR122U/ACR1252U readers), and turn on the card reader option in spicecfg (**Configure**).
2. If the launcher shows a card reader problem under **Details**, click **Fix Card Reader** or run:
   ```bash
   spice2tux fix-card-reader
   ```
   *(Or manually enable `pcscd.socket` and, for ACR122U readers, blacklist `pn533`, `pn533_usb`, and `nfc` in `/etc/modprobe.d/blacklist-pn533.conf`.)*
3. Confirm your reader shows up under `PC/SC readers` with `spice2tux report GAME`.

Games launched by `spice2tux` automatically ignore YubiKey readers so your card reader gets slot 1. Other applications can still use your YubiKey. Run `spice2tux report GAME` to see which readers are ignored, or set `SPICE2TUX_ALLOW_YUBIKEY=1` to show them in the game too.

---

## Uninstalling

```bash
spice2tux uninstall
```

This removes the program, your game shortcuts and your Steam entries. It shows you the list and asks first. Exit Steam before you start if you've added games to it.

- Your settings, key bindings, downloads and Wine prefixes stay in `~/.local/share/spice2tux`, so you can reinstall later. Add `--purge` to delete them too.
- Your game folders are never touched, and neither is a Wine prefix you chose yourself, apart from putting back the DLLs that Spice2Tux replaced.
- **Installed from the tarball?** `./install.sh --uninstall` in the extracted folder does the same, and also takes `--purge`.
- **Installed from the AUR?** Run `spice2tux uninstall` first, then remove the `spice2tux-bin` package with pacman.

---

<details>
<summary><strong>Building from source (developers & packagers)</strong></summary>

Requirements: `gcc`/`g++`, `make`, `pkg-config`, `libpipewire-0.3-dev`, `python3`, and (for the Windows DLL plugins) `x86_64-w64-mingw32-g++` (POSIX threads), `nasm`, `curl`, `tar`.

```bash
# Build the native PipeWire daemon and PC/SC filter, then run unit tests
make all test

# Build all Wine DLL plugins (SpicePipeWireASIO, dsdmo, d3d10warp, SpiceXIF, SpiceREC, SpiceWMA, software recorder)
make plugins

# Install into ~/.local/share/spice2tux and ~/.local/bin/spice2tux
make install
```

Individual plugin targets: `make asio-dll`, `make dsdmo-dll`, `make d3d10warp-dll`, `make polaris-chord-dll`, `make dancerush-dll`, `make wma-dll`, `make play-video-dll`.

</details>

## License

Licensed under GPLv3 (see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
