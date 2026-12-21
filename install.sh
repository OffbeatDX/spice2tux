#!/usr/bin/env bash
# Install spice2x-linux into ~/.local/share/spice2x-linux and ~/.local/bin/spice2x-linux.
# Works from both an extracted GitHub Release tarball and a built source checkout.
set -euo pipefail

src_dir=$(cd "$(dirname "$0")" && pwd)
data_home=${XDG_DATA_HOME:-"$HOME/.local/share"}
install_root=${SPICE2X_LINUX_HOME:-"$data_home/spice2x-linux"}
runtime_dir="$install_root/runtime"
bin_dir=${SPICE2X_LINUX_BIN_DIR:-"$HOME/.local/bin"}

mkdir -p "$install_root/bin" "$install_root/launcher" "$runtime_dir/bin" \
         "$runtime_dir/plugins/record" "$runtime_dir/dxvk" \
         "$runtime_dir/directx" "$runtime_dir/stubs64" "$bin_dir"

# Copy Python launcher package & CLI entry point
install -m 755 "$src_dir/bin/spice2x-linux" "$install_root/bin/spice2x-linux"
rm -rf "$install_root/launcher/spice2x_linux"
cp -a "$src_dir/launcher/spice2x_linux" "$install_root/launcher/spice2x_linux"
find "$install_root/launcher/spice2x_linux" -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
if [[ -f "$src_dir/VERSION" ]]; then
    install -m 644 "$src_dir/VERSION" "$install_root/VERSION"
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
if copy_if_present "$src_dir/runtime/bin/spice2x-pipewire" "$runtime_dir/bin/spice2x-pipewire" 755 || \
   copy_if_present "$src_dir/out/spice2x-pipewire" "$runtime_dir/bin/spice2x-pipewire" 755; then
    installed+=("spice2x-pipewire")
fi

if copy_if_present "$src_dir/runtime/alsa.conf" "$runtime_dir/alsa.conf" 644 || \
   copy_if_present "$src_dir/audio/alsa.conf" "$runtime_dir/alsa.conf" 644; then
    installed+=("alsa.conf")
fi

for dll in SpicePipeWireASIO.dll dsdmo.dll SpiceWMA.dll; do
    if copy_if_present "$src_dir/runtime/plugins/$dll" "$runtime_dir/plugins/$dll" 755 || \
       copy_if_present "$src_dir/out/plugins/$dll" "$runtime_dir/plugins/$dll" 755; then
        installed+=("$dll")
    fi
done

if copy_if_present "$src_dir/runtime/plugins/record/nvEncodeAPI64.dll" "$runtime_dir/plugins/record/nvEncodeAPI64.dll" 755 || \
   copy_if_present "$src_dir/out/plugins/record/nvEncodeAPI64.dll" "$runtime_dir/plugins/record/nvEncodeAPI64.dll" 755; then
    installed+=("record/nvEncodeAPI64.dll")
fi

ln -sfn "$install_root/bin/spice2x-linux" "$bin_dir/spice2x-linux"

if [[ -f "$src_dir/assets/spice2x-linux.svg" ]]; then
    install -Dm644 "$src_dir/assets/spice2x-linux.svg" "$install_root/assets/spice2x-linux.svg"
    install -Dm644 "$src_dir/assets/spice2x-linux.svg" "$data_home/icons/hicolor/scalable/apps/spice2x-linux.svg"
fi

# Use the same Exec escaping as per-game shortcuts, including for custom bin paths.
setup_exec=$(python3 -IB - "$install_root/launcher" "$bin_dir/spice2x-linux" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from spice2x_linux.shortcuts import desktop_exec_quote
print(desktop_exec_quote([sys.argv[2], "--setup"]))
PY
)
install -Dm644 /dev/stdin "$data_home/applications/spice2x-linux.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Spice2x Linux
Comment=Run Spice2x arcade games on Linux
Exec=$setup_exec
Icon=spice2x-linux
Categories=Game;Utility;
Terminal=false
EOF

echo "Installed spice2x-linux to $install_root"
echo "Launcher command: $bin_dir/spice2x-linux"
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
echo "  1. Drop a 64-bit DXVK d3d9.dll into $runtime_dir/dxvk/d3d9.dll (recommended)."
echo "  2. Run: spice2x-linux --game /path/to/game --check"
