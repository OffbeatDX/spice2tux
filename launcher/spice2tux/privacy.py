"""Hide private details in text that players share.

spice2x masks its own list of arguments, but the rest of its log can still show card numbers and server addresses.
Match what the values look like, not the messages around them, because those change between versions.
"""
from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Iterable

from . import game

HIDDEN = "[hidden]"

# The options spice2x masks in its own log, under every name it accepts, plus the server's address.
PRIVATE_OPTIONS = frozenset({
    "url", "p", "r", "card0", "card1", "pinmacro0", "pinmacro1", "network", "netadapterip", "apipass", "obspass",
})


def _options(names: Iterable[str], more: str = "") -> re.Pattern:
    return re.compile(r"(?<![\w-])(--?(?:sp2x-)?(?:" + "|".join(sorted(names, key=len, reverse=True)) +
                      r")(?:[ \t]+|=))" + r"""((?:"[^"\n]*"|'[^'\n]*'|\S+)""" + more + ")", re.I)


_OPTION = _options(name for name in PRIVATE_OPTIONS if len(name) > 1)
# Other programs use -p and -r for ordinary things, so only the launcher's own line counts.
_LAUNCH_LINE = re.compile(r"^Launching:.*", re.M)
_LAUNCH_OPTION = _options(name for name in PRIVATE_OPTIONS if len(name) == 1)
# It has no quotes, so a value with spaces goes on until the next option.
_LAUNCH_VALUE = _options(PRIVATE_OPTIONS, r"\S*(?:[ \t]+(?!-)\S+)*")
# A player's own script, in the setup and in the log. Its arguments can be anything, so only the path is safe to show.
_SCRIPT_LINE = re.compile(
    r"^(Running (?:pre-launch|post-exit) script:[ \t]+|(?:Pre-launch|Post-exit) script[ \t]+)"
    r"""((?:[^\s"'\\]|\\.|"(?:\\.|[^"\\\n])*"|'[^'\n]*')*)([^\n]*)""", re.M)
_SCRIPT_OPTION = re.compile(
    r"(?<![\w-])(--?(?:[\w-]{0,30}[-_])?(?:pass(?:word|wd|phrase)?|token|secret|key)[ \t]+)"
    r"""("[^"\n]*"|'[^'\n]*'|(?!-)\S+)""", re.I)
_SECRET = (r"(?:(?:password|passwd|passphrase|passcode|pincode|secret|token|credential|signature|api[_-]?key|"
           r"authorization)[\w.-]{0,40}|(?:(?<![a-z])|auth|api|obs)(?:pass|pwd|pin)\d?(?!\w))")
_CREDENTIAL = re.compile(
    "(" + _SECRET + r"""\\{0,3}["']?[ \t]*[:=][ \t]*)"""
    r"""("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\\+"[^"\\\n]*(?:\\+[^"\\\n]+)*\\+"|\\*["'][^\n]*|"""
    r"""(?:(?:bearer|basic|token)[ \t]+)?[^\s"'<>\\]+)""", re.I)
_XML = re.compile(r"(<(?:[\w.:-]{0,40}[_.:-])?" + _SECRET + r"(?:\s[^<>\n]{0,200})?>)[^<\n]+(?=<|$)", re.I | re.M)
_URL = re.compile(r"\b(?!file:)([a-z][a-z0-9+.-]{1,20}(?::(?:\\{0,3}/){2}|%3a%2f%2f))(?!\[hidden\])([^\s\"'<>]+)", re.I)
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
_UNIT = (".service", ".socket", ".target", ".timer", ".mount", ".slice", ".path")  # Such as user@1000.service.
_LABEL = r"(?<![\w:-])((?:[a-z_]{3,30}:)?)"
_MAC = re.compile(_LABEL + r"[0-9a-f]{1,2}(?:(?::[0-9a-f]{1,2}){5}|(?:-[0-9a-f]{1,2}){5})(?![\w-]|:\w)", re.I)
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\.?\w)")
_COLONS = re.compile(r"(?<![\w:.%-])[\w.%-]{0,40}(?::[\w.%-]{0,40}){2,12}")
_VERSION = re.compile(r"(?:version|\bver|(?<![:\w-])(?:core|avs2?|ea3|wine|dxvk)|\.dll)(?: string)?[ :=(\"']*$", re.I)
# Cards have 16 hex digits and machine IDs have 20. Addresses in a crash often start with 0000, ffff or 0x, so they
# stay. The launcher names its own game folders with 16 digits too.
_ID = re.compile(
    r"(?<![0-9a-z])(?<!games/)(?<!games\\)(?:[0-9a-f]{40,}|[0-9a-f]{20}|(?!0000|ffff)[0-9a-f]{16}|"
    r"[0-9a-f]{4}([-: ])[0-9a-f]{4}(?:\1[0-9a-f]{4}){2,3})"
    r"(?![0-9a-z])", re.I)
_BYTES = re.compile(_LABEL + r"([0-9a-f]{2}([-: ])[0-9a-f]{2}(?:\3[0-9a-f]{2}){5,})(?![\w-]|:\w)", re.I)
_USER = re.compile(r"([\\/](?:users|home)[\\/]+)(?!\[hidden\]|(?:public|steamuser)(?![\w.-]))"
                   r"[^\\/\s\"':;,)\]}<>]+", re.I)


def mask_args(args: Iterable[str]) -> list[str]:
    """Arguments for the log, with private values masked the way spice2x does it."""
    masked, option = [], ""
    for arg in args:
        masked.append("*****" if option in PRIVATE_OPTIONS else arg)
        if option:
            option = ""  # This was its value, even if it looks like another option.
        elif arg.startswith("-") and len(arg) > 1:
            option = game.canonical_key(arg)
            if option not in game.VALUE_OPTIONS:
                option = ""
    return masked


def _split_end(value: str) -> tuple[str, str]:
    """Punctuation after a value belongs to the text around it."""
    end = len(value)
    bracket = value.find("[")
    while end and value[end - 1] in "),.;]}" and not (value[end - 1] == "]" and 0 <= bracket < end):
        end -= 1
    return value[:end], value[end:]


def _host(address: str) -> str:
    """The host in a URL or in host:port."""
    address = re.split(r"://|:\\+/\\+/", address, maxsplit=1)[-1]
    host = re.split(r"[\\/?#%]", address, maxsplit=1)[0].rpartition("@")[2]
    return host[1:].partition("]")[0] if host.startswith("[") else _split_end(host.partition(":")[0])[0]


def _is_local(host: str) -> bool:
    """Addresses that say nothing about the player, such as this PC's own."""
    if host.casefold() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified or host.startswith("255.")


def _stays(address: str) -> bool:
    return "@" not in address and _is_local(_host(address))


def _masked(value: str) -> bool:
    value = value.strip("\"'\\")
    return value == HIDDEN or not value.strip("*")


def find_private(text: str) -> set[str]:
    """Private values that could also show up on their own elsewhere, such as a server's name."""
    addresses = [match[2] for match in _URL.finditer(text)]
    values = [match[2].strip("\"'") for match in _OPTION.finditer(text)]
    for line in _LAUNCH_LINE.finditer(text):
        values += [match[2].strip("\"'") for match in _LAUNCH_OPTION.finditer(line[0])]
    return _recognizable(addresses, values)


def _recognizable(addresses: list[str], values: list[str]) -> set[str]:
    hosts = {_host(address) for address in [*addresses, *values]}
    # Plain words and short values, such as a PIN, would also match unrelated text.
    return ({host for host in hosts if re.fullmatch(r"[\w-]+(?:\.[\w-]+)+", host) and not _is_local(host)} |
            {value for value in values if re.fullmatch(r"(?=.*\d)[\w-]{8,}", value)})


def configured(info: game.GameInfo) -> set[str]:
    """Private values in a game's settings. Its log can repeat them where they're hard to spot."""
    values = [value.strip(" \"'") for name, value in info.options.items() if name in PRIVATE_OPTIONS]
    return _recognizable([info.ea3_service_url], values)


def _hide_url(match: re.Match) -> str:
    address, after = _split_end(match[2])
    return match[0] if _stays(address) else match[1] + HIDDEN + after


def _hide_option(match: re.Match) -> str:
    value = match[2].strip("\"'")
    return match[0] if _masked(value) or _stays(value) else match[1] + HIDDEN


def _hide_script(match: re.Match) -> str:
    return match[0] if not match[3].strip() else match[1] + (match[2] and match[2] + " ") + HIDDEN


def _hide_credential(match: re.Match) -> str:
    value = match[2]
    if _masked(_split_end(value)[0]):
        return match[0]
    if quoted := re.match(r"""\\*["']""", value):
        closed = len(value) > len(quoted[0]) and value.endswith(quoted[0])
        return match[1] + quoted[0] + HIDDEN + (quoted[0] if closed else "")
    return match[1] + HIDDEN + _split_end(value)[1]


def _hide_ipv4(match: re.Match) -> str:
    try:
        ipaddress.ip_address(match[0])
    except ValueError:
        return match[0]
    before = match.string[max(0, match.start() - 24):match.start()]
    after = match.string[match.end():match.end() + 1]
    # Nothing connects to an address ending in .0, but versions often do.
    version = after not in (":", "+", "/") and (match[0].endswith(".0") or _VERSION.search(before))
    return match[0] if version or _is_local(match[0]) else HIDDEN


def _is_ipv6(text: str) -> bool:
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    # Namespaces such as d3d9::fade are valid addresses too.
    return (len(list(filter(None, text.split(":")))) > 2 or "." in text or
            bool(re.match(r"[23][0-9a-f]{3}:|f[cdef][0-9a-f]{2}:", text, re.I)))


def _hide_ipv6(match: re.Match) -> str:
    """Find an address among text joined by colons, such as a label before it or a port after it."""
    parts = match[0].split(":")
    for skipped in range(min(3, len(parts) - 2)):
        for end in range(len(parts), max(skipped + 2, len(parts) - 3), -1):
            address = ":".join(parts[skipped:end])
            trimmed = address.rstrip(".-")
            if _is_ipv6(trimmed):
                if _is_local(trimmed):
                    return match[0]
                before, after = parts[:skipped], parts[end:]
                return ":".join([*before, HIDDEN + address[len(trimmed):], *after])
    return match[0]


def _hide_id(match: re.Match) -> str:
    return match[0] if _is_table(match[0]) else HIDDEN


def _is_table(text: str) -> bool:
    """Plain numbers with spaces between them are more likely to be a table than a card."""
    return " " in text and text.replace(" ", "").isdigit()


def hide(text: str, private: Iterable[str] = (), home: Path | None = None) -> str:
    """Replace private details. `private` has values found elsewhere, such as earlier in the same log."""
    home = home or Path.home()
    if str(home) != "/":
        text = re.sub(re.escape(str(home)) + r"(?![\w.-])", "~", text)
        text = re.sub(r"([\\/]media[\\/]+)" + re.escape(home.name) + r"(?![\w.-])", rf"\1{HIDDEN}", text)
    text = _USER.sub(rf"\1{HIDDEN}", text)
    values = sorted({*private, *find_private(text)}, key=len, reverse=True)
    text = _SCRIPT_LINE.sub(_hide_script, text)
    text = _URL.sub(_hide_url, text)
    text = _LAUNCH_LINE.sub(lambda line: _LAUNCH_VALUE.sub(_hide_option, line[0]), text)
    for pattern in (_OPTION, _SCRIPT_OPTION):
        text = pattern.sub(_hide_option, text)
    text = _EMAIL.sub(lambda match: match[0] if match[0].endswith(_UNIT) else HIDDEN, text)
    if values:
        text = re.sub(r"(?<![\w.-])(?:[\w-]{1,63}\.){0,5}(?:" + "|".join(map(re.escape, values)) + r")(?![\w-])",
                      HIDDEN, text, flags=re.I)
    text = _XML.sub(rf"\1{HIDDEN}", text)
    text = _CREDENTIAL.sub(_hide_credential, text)
    text = _MAC.sub(rf"\1{HIDDEN}", text)
    text = _BYTES.sub(lambda match: match[0] if _is_table(match[2]) else match[1] + HIDDEN, text)
    text = _COLONS.sub(_hide_ipv6, text)
    text = _IPV4.sub(_hide_ipv4, text)
    return _ID.sub(_hide_id, text)
