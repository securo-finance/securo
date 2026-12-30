"""Text in the characters the layout takes: printable Latin-1 (`TSString`)."""
from __future__ import annotations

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


def _printable(character: str) -> bool:
    return " " <= character <= "~" or "\xa1" <= character <= "ÿ" and character != "\xad"


def to_latin(value: str) -> tuple[str, bool]:
    """The text, one line per line, and whether a letter or number was lost.

    An accent outside Latin-1 is dropped and the letter stays. Emoji and other
    symbols go without a word: nothing about the service depends on them.
    """
    kept: list[str] = []
    lost = False
    value = unicodedata.normalize("NFC", value.replace("\r\n", "\n")).translate(_SAME)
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
