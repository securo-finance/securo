"""When the tax reform changes the note. Every date of it is here, with its source.

Read again on 2026-12-28: layout 1.02 (schemas of 2026-12-08), Annex I v1.02 of
2026-12-10 and Technical Note 008 v1.03.01 of 2026-12-15. Acts to come were
announced with the joint notice, so these are the lines to check first.

**Two calendars.** The acts say what a company owes and the validator says which
note is accepted. They disagree on Simples and MEI: the acts spare them from
declaring IBS and CBS until 2027-02-28, and rule E0855 refuses their note without
it since 2026-10-01. The validator is followed, since a refused note is worth
nothing and declaring early costs nothing. This changes when Annex I does.

- Annex I, sheet "RN DPS_NFS-e 1.02":
  https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo-i-sefin-adn-dps-nfse-snnfse-v1-02-20261210.xlsx
- Joint notice of Receita Federal and CGIBS, 2026-12-23:
  https://cgibs.gov.br/comite-gestor-do-ibs-e-receita-federal-emitem-comunicado-conjunto-sobre-adiamento-da-reforma-tributaria
- Technical Note 008:
  https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/rtc/nt-008-se-cgnfse-danfse-20261215-v-1-03-01.pdf
"""
from __future__ import annotations

from datetime import date

#: IBS and CBS are accepted from here. Annex I, rule E0850.
CONSUMPTION_TAX_ALLOWED = date(2026, 1, 1)
#: And asked of every regime from here. Annex I, rule E0855.
CONSUMPTION_TAX_REQUIRED = date(2026, 10, 1)
#: The printed note has a line for PIS and COFINS up to here. Technical Note 008, note 7.
PIS_COFINS_LINE_ENDS = date(2027, 1, 1)
#: They are due until the day before, when CBS and IBS start being. Joint notice.
#: Until then the note highlights CBS and IBS as a test and nobody pays them.
CONSUMPTION_TAX_DUE = date(2027, 3, 1)


def consumption_tax_allowed(competence: date) -> bool:
    return competence >= CONSUMPTION_TAX_ALLOWED


def consumption_tax_required(competence: date) -> bool:
    return competence >= CONSUMPTION_TAX_REQUIRED


def shows_pis_cofins(competence: date, declared: bool) -> bool:
    """Whether the printed note has their line.

    The note was written before they were extended to February. In those two months
    the line is there only for who declared them, so no tax on the note goes unsaid.
    """
    if competence < PIS_COFINS_LINE_ENDS:
        return True
    return declared and competence < CONSUMPTION_TAX_DUE
