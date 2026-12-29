<p align="center">
  <img src="assets/spice2tux.svg" width="112" height="112" alt="Spice2Tux logo">
</p>

<h1 align="center">Spice2Tux</h1>

<p align="center">Run spice2x games on Linux with ease.</p>

<p align="center">
  <a href="https://github.com/OffbeatDX/spice2tux/releases/latest"><strong>Download</strong></a> ·
  <a href="https://aur.archlinux.org/packages/spice2tux-bin">AUR</a> ·
  <a href="#add-a-game">Add a game</a> ·
  <a href="#fix-a-problem">Fix a problem</a> ·
  <a href="#terminal-commands">Terminal commands</a>
</p>

<p align="center">
  <img src="assets/screenshots/launcher.png" width="100%" alt="The Spice2Tux launcher, with a list of games on the left and the Play button and settings of the selected game on the right">
</p>

Spice2Tux is a Linux launcher and runtime for official [spice2x](https://github.com/spice2x/spice2x.github.io).

- **Guided setup:** installs spice2x, DXVK, DirectX, LAV Filters and NVIDIA stubs when a game needs them, and tells you when spice2x or DXVK has an update.
- **Low-latency sound:** supported games play straight to PipeWire, down to 16-frame buffers.
- **Stay awake:** keeps the screen from sleeping, blanking or locking while a game is running.
- **Per-game setup:** choose a Wine or Proton version, add pre-launch and post-exit scripts, or create menu and Steam shortcuts.
- **Setup backups:** backs up your controls and settings before you change them in spicecfg, so you can go back.
- **Clean game folders:** only adds spice2x to your game folders.

## Built-in Linux & Wine fixes

- **Controller lights & card readers:** one-click setup for arcade controller HID lights and PC/SC readers.
- **Display & subscreens:** makes refresh rates, portrait rotation, multi-monitor layouts and fullscreen subscreen touch work across X11 and Wayland desktops.
- **DirectSound effects:** drop-in 32-bit and 64-bit effects so EQ, echo, reverb and other DSP work under Wine.
- **Play recording & webcams:** hardware-accelerated play recording (with CPU fallback) and Linux webcam support.
- **Audio, video & locale:** workarounds for missing Wine codecs, exclusive-mode audio, video playback crashes, and fonts on non-English desktops.

## Install

You need Python 3.10 or later, Wine 10.1 or later (or a recent Proton), PipeWire, and Vulkan drivers for your graphics card. The launcher checks for the rest, and usually gives you the command to install what's missing. On Hyprland, use version 0.57 or later with a Lua config.

**Arch Linux:** install [`spice2tux-bin`](https://aur.archlinux.org/packages/spice2tux-bin) from the AUR.

**Other distros:** download the `.tar.gz` from the [latest release](https://github.com/OffbeatDX/spice2tux/releases/latest), then run:

```bash
tar -xf spice2tux-*-linux-x86_64.tar.gz
cd spice2tux-*/
./install.sh
```

To update, do the same with the new version. When one is out, an icon shows up next to the version number in Spice2Tux.

## Add a game

1. Open **Spice2Tux**, click **Add Game** and choose the game's folder, or a folder with several games in it.
2. Install what the launcher says is missing.
3. Click **Configure** to set up your controls, card reader and patches in spicecfg.
4. Click **Play**.

<p align="center">
  <img src="assets/screenshots/setup.png" width="100%" alt="A newly added game with an Install All button above the three things it still needs: spice2x, DXVK and DirectX">
</p>

## Tips

- Games run in full screen. To play in a window, turn on **Windowed Mode** in spicecfg.
- With one monitor, press Page Up to show or hide the subscreen.
- If you use a 60 Hz patch, set the **Screen refresh rate** to 60 Hz.
- Under **Add a shortcut to**, you can add a game to your applications menu, desktop or Steam.
- Installed a newer version of a game? **Import** brings over the setup from your other one, without its patches.
- Changed something by mistake? **Restore** brings back an earlier setup.
- Moved a game? Select it and click **Locate Folder** to keep its settings.

## Fix a problem

These settings are in the launcher, some of them under **Advanced**.

| Problem | Try this |
| --- | --- |
| The sound crackles | Set **Audio buffer** to Balanced or Safe. After repeated dropouts, Spice2Tux suggests a size to try. |
| Notes or sound effects are missing | Try **Use Wine’s sound effects** or **Use Wine’s music decoder**. |
| An Xbox or PlayStation controller doesn't work | Set **Controller type** to Gamepad. |
| Your arcade controller's lights don't work | Click **Fix Lights** on the game's page. If you closed that message, it's also under **Ready to play**. |
| Your card reader isn't found | Turn it on in spicecfg, then click **Ready to play** to see what it needs. |
| The game doesn't start, or looks wrong | Try another **Wine version**. |
| The game stutters on an AMD card | Set **AMD GPU clock speed** to Standard or Peak. |

Still stuck? Click **Share Diagnostics** and [open an issue](https://github.com/OffbeatDX/spice2tux/issues) with the file it makes. Server addresses, card numbers and passwords are hidden, but check it before you post it.

## Terminal commands

You can also do everything in a terminal:

```bash
spice2tux setup       # Add a game and set it up step by step
spice2tux play        # Start a game
spice2tux configure   # Open spicecfg
spice2tux settings    # Show or change a game's settings
spice2tux help        # See all commands
```

If you have more than one game, add its name, such as `spice2tux play "My Game"`.

## Uninstall

```bash
spice2tux uninstall
```

Your settings stay in case you reinstall. Add `--purge` to delete them too. Your game folders are never touched. If you installed from the AUR, remove the package afterwards.

## Build from source

You need `gcc`, `g++`, `make`, `pkg-config` and the PipeWire and `libva` development files. The Windows plugins also need `x86_64-w64-mingw32-g++` and `i686-w64-mingw32-g++` with POSIX threads, `nasm`, `curl` and `xz`.

```bash
make all plugins test
make install
```

## License

GPLv3. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
