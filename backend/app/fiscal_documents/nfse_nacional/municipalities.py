"""The municipalities of Brazil by IBGE code, which is all a note says of most of them.

From IBGE's own list, read on 2026-12-27:
https://servicodados.ibge.gov.br/api/v1/localidades/municipios?view=nivelado&orderBy=id
"""
from __future__ import annotations

import csv
from functools import lru_cache
from pathlib import Path

_FILE = Path(__file__).parent / "assets" / "municipalities.csv"

#: The first two digits of a municipality's code are its state's.
STATES = {
    "11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO",
    "21": "MA", "22": "PI", "23": "CE", "24": "RN", "25": "PB", "26": "PE", "27": "AL",
    "28": "SE", "29": "BA", "31": "MG", "32": "ES", "33": "RJ", "35": "SP", "41": "PR",
    "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF",
}  # fmt: skip


@lru_cache
def municipalities() -> dict[str, str]:
    with _FILE.open(encoding="utf-8", newline="") as file:
        return dict(csv.reader(file))


def state_of(code: str | None) -> str | None:
    return STATES.get((code or "")[:2])
