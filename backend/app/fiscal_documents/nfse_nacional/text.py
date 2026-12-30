"""Text in the characters the layout takes: printable Latin-1 (`TSString`)."""
from __future__ import annotations

import re
import unicodedata

#: Written differently in Latin-1, and what an editor or a phone types by itself.
_SAME = str.maketrans(
    {
        **dict.fromkeys("‐‑‒–—―−", "-"),
        **dict.fromkeys("‘’‚‛′", "'"),
        **dict.fromkeys("“”„‟″", '"'),
        **dict.fromkeys("•‣◦●▪", "-"),
        "…": "...",
        "\u2044": "/",
        "€": "EUR",
        "™": "(TM)",
        "Ł": "L",
        "ł": "l",
        "Đ": "D",
        "đ": "d",
        "Œ": "OE",
        "œ": "oe",
        "ı": "i",
        "\t": " ",
        "\r": "\n",
        " ": "\n",
        " ": "\n",
    }
)

#: Raised digits and signs, what they stand on, and the slash of a fraction.
_RAISED = re.compile(r"((?:(?![¹²³⁰⁴-⁹])[\w)\]])?)([¹²³⁰⁴-⁹⁺⁻]+)(\u2044?)")


def _lower(raised: re.Match[str]) -> str:
    """Raised numbers on the line without joining the one before: "10⁴" is not 104."""
    base, number, slash = raised.groups()
    if not slash and all(map(_printable, number)):
        return raised[0]
    plain = unicodedata.normalize("NFKD", number).translate(_SAME)
    if slash:
        return f"{base}{' ' if base.isdigit() else ''}{plain}{slash}"
    return f"{base}{'^' if base else ''}{plain}"


def _printable(character: str) -> bool:
    return " " <= character <= "~" or "\xa1" <= character <= "ÿ" and character != "\xad"


def to_latin(value: str) -> tuple[str, bool]:
    """The text, one line per line, and whether a letter or number was lost.

    An accent outside Latin-1 is dropped and the letter stays. Emoji and other
    symbols go without a word: nothing about the service depends on them.
    """
    kept: list[str] = []
    lost = False
    value = unicodedata.normalize("NFC", value.replace("\r\n", "\n"))
    value = _RAISED.sub(_lower, value).translate(_SAME)
    for character in value:
        if _printable(character) or character == "\n":
            kept.append(character)
        elif character.isspace():
            kept.append(" ")
        else:
            same = unicodedata.normalize("NFKD", character).translate(_SAME)
            plain = [each for each in same if _printable(each)]
            # "1⅓" is 1 1/3, and not 11/3.
            if "/" in plain and kept and kept[-1][-1:].isdigit():
                kept.append(" ")
            kept += plain
            lost = lost or (not plain and character.isalnum())
    lines = (" ".join(line.split()) for line in "".join(kept).split("\n"))
    return "\n".join(line for line in lines if line), lost
