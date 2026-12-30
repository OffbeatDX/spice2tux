#!/usr/bin/env bash
# Install spice2tux into ~/.local/share/spice2tux and ~/.local/bin/spice2tux.
# Works from both an extracted GitHub Release tarball and a built source checkout.
set -euo pipefail

src_dir=$(cd "$(dirname "$0")" && pwd)
data_home=${XDG_DATA_HOME:-"$HOME/.local/share"}
install_root=${SPICE2TUX_HOME:-"$data_home/spice2tux"}
runtime_dir="$install_root/runtime"
bin_dir=${SPICE2TUX_BIN_DIR:-"$HOME/.local/bin"}

usage() {
    echo "Usage: ./install.sh                                Install or update Spice2Tux"
    echo "       ./install.sh --uninstall [--purge] [--yes]  Remove it, its shortcuts and Steam entries"
    echo "  --purge   Also delete settings, downloads and Wine prefixes"
    echo "  --yes     Don't ask first"
}

uninstall=0
uninstall_args=()
for arg in "$@"; do
    case "$arg" in
        --uninstall) uninstall=1 ;;
        --purge|--yes|-y) uninstall_args+=("$arg") ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option $arg" >&2; usage >&2; exit 2 ;;
    esac
done
if (( uninstall )); then
    exec python3 -IBc 'import sys
sys.path.insert(0, sys.argv[1])
from spice2tux.uninstall import from_installer
sys.exit(from_installer(*sys.argv[2:]))' "$src_dir/launcher" "$install_root" "$bin_dir" "${uninstall_args[@]}"
elif (( ${#uninstall_args[@]} )); then
    echo "${uninstall_args[0]} only goes with --uninstall" >&2
    exit 2
fi

mkdir -p "$install_root/bin" "$install_root/launcher" "$runtime_dir/bin" "$runtime_dir/lib" \
         "$runtime_dir/plugins/record" "$runtime_dir/plugins/x32" "$runtime_dir/dxvk" \
         "$runtime_dir/directx" "$runtime_dir/stubs64" "$bin_dir"
# The command and the menu entry need full paths.
install_root=$(cd "$install_root" && pwd)
runtime_dir="$install_root/runtime"
bin_dir=$(cd "$bin_dir" && pwd)

# Copy Python launcher package & CLI entry point
install -m 755 "$src_dir/bin/spice2tux" "$install_root/bin/spice2tux"
rm -rf "$install_root/launcher/spice2tux"
cp -a "$src_dir/launcher/spice2tux" "$install_root/launcher/spice2tux"
find "$install_root/launcher/spice2tux" -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
if [[ -f "$src_dir/VERSION" ]]; then
    install -m 644 "$src_dir/VERSION" "$install_root/VERSION"
else
    rm -f "$install_root/VERSION"  # From a release that was here before.
fi

# Copy runtime binaries & DLLs (supports release `runtime/` or source `out/` layout)
copy_if_present() {
    local src="$1" dst="$2" mode="$3"
    if [[ -f "$src" ]]; then
        install -m "$mode" "$src" "$dst"
        return 0
    fi
    return 1
}

installed=()
if copy_if_present "$src_dir/runtime/bin/spice2tux-pipewire" "$runtime_dir/bin/spice2tux-pipewire" 755 || \
   copy_if_present "$src_dir/out/spice2tux-pipewire" "$runtime_dir/bin/spice2tux-pipewire" 755; then
    installed+=("spice2tux-pipewire")
fi

if copy_if_present "$src_dir/runtime/bin/spice2tux-encoder" "$runtime_dir/bin/spice2tux-encoder" 755 || \
   copy_if_present "$src_dir/out/spice2tux-encoder" "$runtime_dir/bin/spice2tux-encoder" 755; then
    installed+=("spice2tux-encoder")
fi

if copy_if_present "$src_dir/runtime/bin/spice2tux-camera" "$runtime_dir/bin/spice2tux-camera" 755 || \
   copy_if_present "$src_dir/out/spice2tux-camera" "$runtime_dir/bin/spice2tux-camera" 755; then
    installed+=("spice2tux-camera")
fi

filter=libspice2tux-pcsc-filter.so
if copy_if_present "$src_dir/runtime/lib/$filter" "$runtime_dir/lib/$filter" 755 || \
   copy_if_present "$src_dir/out/$filter" "$runtime_dir/lib/$filter" 755; then
    installed+=("$filter")
fi

if copy_if_present "$src_dir/runtime/alsa.conf" "$runtime_dir/alsa.conf" 644 || \
   copy_if_present "$src_dir/audio/alsa.conf" "$runtime_dir/alsa.conf" 644; then
    installed+=("alsa.conf")
fi

for dll in SpicePipeWireASIO.dll dsdmo.dll x32/dsdmo.dll d3d10warp.dll SpiceWMA.dll SpiceXIF.dll SpiceREC.dll SpiceTouch.dll SpicePacing.dll SpiceCamera.dll; do
    if copy_if_present "$src_dir/runtime/plugins/$dll" "$runtime_dir/plugins/$dll" 755 || \
       copy_if_present "$src_dir/out/plugins/$dll" "$runtime_dir/plugins/$dll" 755; then
        installed+=("$dll")
    fi
done

if copy_if_present "$src_dir/runtime/plugins/record/nvEncodeAPI64.dll" "$runtime_dir/plugins/record/nvEncodeAPI64.dll" 755 || \
   copy_if_present "$src_dir/out/plugins/record/nvEncodeAPI64.dll" "$runtime_dir/plugins/record/nvEncodeAPI64.dll" 755; then
    installed+=("record/nvEncodeAPI64.dll")
fi

ln -sfn "$install_root/bin/spice2tux" "$bin_dir/spice2tux"

if [[ -f "$src_dir/assets/spice2tux.svg" ]]; then
    install -Dm644 "$src_dir/assets/spice2tux.svg" "$install_root/assets/spice2tux.svg"
    install -Dm644 "$src_dir/assets/spice2tux.svg" "$data_home/icons/hicolor/scalable/apps/spice2tux.svg"
fi

# Use the same Exec escaping as per-game shortcuts, including for custom bin paths.
launcher_exec=$(python3 -IB - "$install_root/launcher" "$bin_dir/spice2tux" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from spice2tux.shortcuts import desktop_exec_quote
print(desktop_exec_quote([sys.argv[2]]))
PY
)
install -Dm644 /dev/stdin "$data_home/applications/spice2tux.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Spice2Tux
Comment=Run spice2x arcade games on Linux
Exec=$launcher_exec
Icon=spice2tux
Categories=Game;Utility;
Terminal=false
EOF

echo "Installed spice2tux to $install_root"
echo "Launcher command: $bin_dir/spice2tux"
if [[ ${#installed[@]} -gt 0 ]]; then
    echo "Runtime components: ${installed[*]}"
fi

case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *)
        echo ""
        echo "Note: $bin_dir is not on your PATH. Add this to your shell profile:"
        echo "  export PATH=\"$bin_dir:\$PATH\""
        ;;
esac

echo ""
echo "Next steps:"
echo "  - Open Spice2Tux from your desktop application menu (or run: spice2tux)."
echo "  - Or set up a game in the terminal: spice2tux setup"
