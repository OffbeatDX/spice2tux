"""Replacements for the Japanese Windows fonts that older games ask for.

Without these fonts, Wine falls back to one with no Japanese characters, and the text turns into empty boxes.
"""
import re
import subprocess as sp
from pathlib import Path

REPLACEMENTS_KEY = r"Software\Wine\Fonts\Replacements"

# Fontconfig's own choice for Japanese can be a Korean or Chinese font, so go by name, best first.
_MONOSPACE = (
    "MS Gothic", "Noto Sans Mono CJK JP", "IPAGothic", "IPAexGothic", "VL Gothic", "TakaoGothic", "Ume Gothic",
    "BIZ UDGothic", "M+ 1m", "Source Han Code JP", "Noto Sans CJK JP", "Noto Sans JP", "Source Han Sans JP",
)
_PROPORTIONAL = (
    "Noto Sans CJK JP", "Noto Sans JP", "Source Han Sans JP", "IPAPGothic", "IPAexGothic", "VL PGothic",
    "TakaoPGothic", "Ume P Gothic", "BIZ UDPGothic", "M+ 1p", "MS PGothic", "Noto Sans Mono CJK JP",
)
_WANTED = {
    "MS Gothic": _MONOSPACE,
    "ＭＳ ゴシック": _MONOSPACE,
    "ＤＦＰ中丸ゴシック体": _PROPORTIONAL,
    "ＤＦＧ中丸ゴシック体": _PROPORTIONAL,
}


def misread_name(name: str) -> str:
    """How Wine sees a Japanese name from a game that doesn't use Unicode.

    The game sends Shift-JIS (CP932), but Wine reads it as CP1252 in the locale games run in.
    """
    # Python rejects the five bytes that CP1252 leaves undefined. Windows keeps their value.
    return "".join(bytes([byte]).decode("cp1252") if byte not in (0x81, 0x8D, 0x8F, 0x90, 0x9D) else chr(byte)
                   for byte in name.encode("cp932"))


def installed_families() -> set[str]:
    """Every name of the installed fonts that cover Japanese. Wine can't use bitmap fonts, so they're left out."""
    try:
        result = sp.run(["fc-list", ":lang=ja:outline=true", "--format", "%{family}\n"],
                        capture_output=True, timeout=10, check=True)
    except (OSError, sp.SubprocessError):
        return set()
    names = re.split(r"[,\n]", result.stdout.decode("utf-8", "replace"))
    return {name.strip() for name in names} - {""}


def choose(families: set[str]) -> dict[str, str]:
    """A replacement for each font name a game can ask for, or nothing without a Japanese font."""
    if not families:
        return {}
    chosen = {}
    for name, preferred in _WANTED.items():
        font = next((font for font in preferred if font in families), None) or min(families)
        chosen |= {alias: font for alias in (name, misread_name(name)) if alias != font}
    return chosen


def existing_replacements(prefix: Path) -> set[str]:
    """The font names that already have a replacement in this prefix, casefolded."""
    names = set()
    header = f"[{REPLACEMENTS_KEY}]".replace("\\", r"\\").casefold()
    section = False
    try:
        with (prefix / "user.reg").open(encoding="utf-8", errors="replace") as registry:
            for line in registry:
                if line.startswith("["):
                    if section:
                        break
                    section = line.casefold().startswith(header)
                elif section and (match := re.match(r'"((?:[^"\\]|\\.)*)"=', line)):
                    # Wine writes other characters as \x and up to four hex digits.
                    names.add(re.sub(r"\\(?:x([0-9a-fA-F]{1,4})|(.))",
                                     lambda m: chr(int(m[1], 16)) if m[1] else m[2], match[1]).casefold())
    except OSError:
        pass
    return names


def missing_replacements(prefix: Path) -> dict[str, str]:
    """The replacements to add. Anything already set can be the player's own choice, so it stays."""
    existing = existing_replacements(prefix)
    wanted = {alias for name in _WANTED for alias in (name, misread_name(name))}
    if all(name.casefold() in existing for name in wanted):
        return {}  # Don't look for fonts on every launch.
    return {name: font for name, font in choose(installed_families()).items() if name.casefold() not in existing}


def registry_file(replacements: dict[str, str]) -> bytes:
    """A .reg file. Only this format keeps Japanese names intact in every locale."""
    def quote(text: str) -> str:
        return '"' + re.sub(r'(["\\])', r"\\\1", text) + '"'

    lines = ["Windows Registry Editor Version 5.00", "", rf"[HKEY_CURRENT_USER\{REPLACEMENTS_KEY}]",
             *(f"{quote(name)}={quote(font)}" for name, font in replacements.items()), ""]
    return b"\xff\xfe" + "\r\n".join(lines).encode("utf-16-le")
