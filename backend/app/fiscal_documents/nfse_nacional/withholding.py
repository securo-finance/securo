"""The federal taxes a customer keeps back, and pays, in the company's name.

Whether they are due depends on the service and on the contract, so the person
says it, and it is remembered with the client. What is worked out here is how
much. Read on 2026-12-28:

- Income tax, 1% or 1.5% by the kind of service, and CSLL, 1%: Normative
  Instruction RFB 2356 of 2026-12-15, articles 2 to 6.
  https://normasinternet2.receita.fazenda.gov.br/#/consulta/externa/155214
- CSLL 1%, COFINS 3% and PIS 0.65%, withheld together: Law 10833, article 31.
  https://www.planalto.gov.br/ccivil_03/leis/2003/l10.833.htm
- Social security, 11%: Law 8212, article 31.
  https://www.planalto.gov.br/ccivil_03/leis/l8212cons.htm

The law goes by the day of the payment, which isn't known when the note is
issued: the note's competence date stands for it.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.fiscal_documents.nfse_nacional.reform import CONSUMPTION_TAX_DUE

_CSLL = Decimal("1.00")
_WITH_PIS_COFINS = Decimal("4.65")


def social_rate(competence: date) -> Decimal:
    """CSLL with PIS and COFINS, and CSLL alone once those two end."""
    return _WITH_PIS_COFINS if competence < CONSUMPTION_TAX_DUE else _CSLL


def social_name(competence: date) -> str:
    return "PIS/COFINS/CSLL" if competence < CONSUMPTION_TAX_DUE else "CSLL"


def social_codes(competence: date) -> tuple[str, str]:
    """`CST` and `tpRetPisCofins`: taxed and all three withheld, or CSLL alone."""
    return ("01", "3") if competence < CONSUMPTION_TAX_DUE else ("00", "8")
