#!/usr/bin/env bash
# Stage the spice2tux-bin AUR recipe from a published GitHub Release or a draft (--draft).
set -euo pipefail

draft=false
pkgrel=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --draft)
            draft=true
            shift
            ;;
        --pkgrel)
            pkgrel=${2:-}
            shift 2
            ;;
        *)
            break
            ;;
    esac
done
version=${1:-}
version=${version#v}
pattern='^[1-9][0-9]{3}\.([1-9]|1[0-2])\.([1-9]|[12][0-9]|3[01])\.[1-9][0-9]{0,4}$'
if (( $# != 1 )) || [[ ! $version =~ $pattern ]] || (( ${version##*.} > 65535 )) || [[ ! $pkgrel =~ ^[1-9][0-9]*$ ]]; then
    echo "Usage: $0 [--draft] [--pkgrel N] [v]YYYY.M.D.count" >&2
    exit 2
fi

here=$(cd "$(dirname "$0")" && pwd)
cd "$here/../../.."
out="$PWD/dist/aur/$version"
if [[ $pkgrel != 1 ]]; then
    out="$PWD/dist/aur/$version-$pkgrel"
fi
if [[ -e $out ]]; then
    echo "$out already exists. Move it aside before preparing this version again." >&2
    exit 1
fi

mkdir -p dist/aur
work=$(mktemp -d "$PWD/dist/aur/.prepare.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
export SRCDEST="$work/downloads" BUILDDIR="$work/build"
mkdir "$SRCDEST" "$BUILDDIR" "$work/recipes"

repo=OffbeatDX/spice2tux
archive="spice2tux-$version-linux-x86_64.tar.gz"

asset_hash() {
    jq -er --arg name "$1" '.assets[] | select(.name == $name) | .digest
        | select(test("^sha256:[0-9a-f]{64}$")) | ltrimstr("sha256:")' "$work/release.json" || {
        echo "Missing asset or SHA-256 digest for $1" >&2
        exit 1
    }
}

if [[ $draft == true ]]; then
    gh release view "v$version" --repo "$repo" --json assets > "$work/release.json"
    gh release download "v$version" --repo "$repo" -p "$archive" -D "$SRCDEST"
    expected_hash=$(asset_hash "$archive")
    archive_hash=$(sha256sum < "$SRCDEST/$archive")
    archive_hash=${archive_hash%% *}
    if [[ $archive_hash != "$expected_hash" ]]; then
        echo "Downloaded $archive hash mismatch: got $archive_hash, expected $expected_hash" >&2
        exit 1
    fi
else
    curl -fsSL "https://api.github.com/repos/$repo/releases/tags/v$version" -o "$work/release.json"
    archive_hash=$(asset_hash "$archive")
fi

pkg=spice2tux-bin
mkdir "$work/recipes/$pkg"
cd "$work/recipes/$pkg"
cp "$here/$pkg/"{PKGBUILD,LICENSE} .
sed -i -E "s/^pkgver=.*/pkgver=$version/; s/^pkgrel=.*/pkgrel=$pkgrel/; /^sha256sums=/s/[a-f0-9]{64}/$archive_hash/" PKGBUILD

makepkg --verifysource
makepkg --printsrcinfo > .SRCINFO

if [[ $draft == true ]]; then
    mkdir -p "$work/recipes/.draft-cache"
    cp "$SRCDEST/$archive" "$work/recipes/.draft-cache/$archive"
fi

cd "$here"
mv -T "$work/recipes" "$out"
echo "Ready for review in $out/$pkg"
if [[ $draft == true ]]; then
    echo "Build locally before publishing with: SRCDEST=\"$out/.draft-cache\" makepkg -f (inside $out/$pkg)"
fi
