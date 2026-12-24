<p align="center">
  <img src="assets/spice2tux.svg" width="112" height="112" alt="Spice2Tux logo">
</p>

<h1 align="center">Spice2Tux</h1>

<p align="center">Run spice2x games on Linux.</p>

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

Spice2Tux runs games with the official, unmodified [spice2x](https://github.com/spice2x/spice2x.github.io), and sets up Wine, sound and your monitors for you.

- **Guided setup:** installs spice2x, DXVK and DirectX when a game needs them.
- **Low-latency sound:** supported games play straight to PipeWire.
- **Refresh rate:** switches your monitor to the rate the game expects, and back when you quit.
- **Subscreens:** on a second monitor with touch, or over the game if you only have one.
- **Card readers:** works with PC/SC readers, and fixes common driver problems in one click.
- **Clean game folders:** only adds spice2x, so you can share the folder with Windows.

## Install

You need Python 3.10 or later, Wine 10.1 or later (or a recent Proton), PipeWire, and Vulkan drivers for your graphics card. The launcher checks for the rest, and usually gives you the command to install what's missing.

**Arch Linux:** install [`spice2tux-bin`](https://aur.archlinux.org/packages/spice2tux-bin) from the AUR.

**Other distros:** download the `.tar.gz` from the [latest release](https://github.com/OffbeatDX/spice2tux/releases/latest), then run:

```bash
tar -xf spice2tux-*-linux-x86_64.tar.gz
cd spice2tux-*/
./install.sh
```

To update, do the same with the new version.

## Add a game

1. Open **Spice2Tux**, click **Add Game** and choose the game's folder.
2. Install what the launcher says is missing.
3. Click **Configure** to set up your controls, card reader and patches in spicecfg.
4. Click **Play**.

<p align="center">
  <img src="assets/screenshots/setup.png" width="100%" alt="A newly added game with three steps left, each with its own button: Install spice2x, Install DXVK and Install DirectX">
</p>

## Tips

- Games run in full screen. To play in a window, turn on **Windowed Mode** in spicecfg.
- With one monitor, press Page Up to show or hide the subscreen.
- If you use a 60 Hz patch, set **Main screen refresh rate** to 60 Hz.
- Under **Shortcuts**, you can add a game to your applications menu or to Steam.

## Fix a problem

These settings are in the launcher, some of them under **Advanced & Troubleshooting**.

| Problem | Try this |
| --- | --- |
| The sound crackles | Set **Audio buffer** to Balanced or Safe. |
| Notes or sound effects are missing | Try the **Audio Compatibility Fallbacks**. |
| An Xbox or PlayStation controller doesn't work | Set **Controller type** to Gamepad. |
| Your card reader isn't found | Turn it on in spicecfg, then open **Details** to see what it needs. |
| The game doesn't start, or looks wrong | Try another **Wine version**. |
| The game stutters on an AMD card | Set **AMD GPU clock speed** to Standard or Peak. |

Still stuck? Open **Details**, click **Copy Diagnostics**, and [open an issue](https://github.com/OffbeatDX/spice2tux/issues) with the result. Check it before you post it, because it includes part of the game's log.

### HID controller lights

For 64-bit spice2x, open **Advanced & Troubleshooting → HID lighting** in Spice2Tux. Select one or more controllers from the dropdown. Press Escape or click outside to close it. Click **Refresh devices** after plugging it in. The list includes other USB HID devices such as keyboards and mice. Each checkbox covers all devices with the same USB ID.

1. If the picker shows missing or partial access, replace the pocket-iidx example IDs (`1ccf:8048`) with yours in lowercase. Add this line to `/etc/udev/rules.d/71-controller-hidraw.rules`, run `sudo udevadm control --reload` and reconnect the controller.

   ```
   SUBSYSTEM=="hidraw", KERNEL=="hidraw*", ATTRS{idVendor}=="1ccf", ATTRS{idProduct}=="8048", MODE="0660", TAG+="uaccess"
   ```

2. Unplugged controllers stay selected. You can also enter USB IDs manually under **Selected USB IDs**, separated by commas. From a terminal, use `spice2tux settings "My Game" hid-lighting=1CCF:8048`.
3. Run **Configure** and rebind the controller. On pocket-iidx, buttons and the turntable use `COL01` (X axis for the turntable). Lights use `COL02`, instances 1–7 for the keys, 9 for Start, 10–11 for Effect and VEFX, and 13–15 for turntable RGB.

Use a dedicated prefix. Spice2Tux adds IDs to WineBus `EnableHidraw` in that prefix, including for other games sharing it. It waits about five seconds for devices before Play and Configure, and temporarily loads a proxy for Wine's `hid.dll`. Move any previous manual HID proxy out of the game folder first.

Clear the field or use `hid-lighting=default` to disable the proxy and startup delay. To revert to SDL bindings, also remove your IDs from `HKLM\System\CurrentControlSet\Services\WineBus\EnableHidraw` in the prefix's registry editor and restart Wine.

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

You need `gcc`, `g++`, `make`, `pkg-config` and the PipeWire development files. The Windows plugins also need `x86_64-w64-mingw32-g++` with POSIX threads, `nasm`, `curl` and `xz`.

```bash
make all plugins test
make install
```

## License

GPLv3. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
