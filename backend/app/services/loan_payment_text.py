"""Localized labels for system-generated past loan payment entries."""

from collections.abc import Iterable
from typing import Optional

_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "payments_suffix": "Payments",
        "installment": "{loan} — Installment #{number}",
        "installment_principal": "Installment #{number} (principal)",
        "readjustment_installment": "Loan readjustment (installment #{number})",
        "readjustment": "Loan readjustment",
    },
    "pt-BR": {
        "payments_suffix": "Pagamentos",
        "installment": "{loan} — Parcela #{number}",
        "installment_principal": "Parcela #{number} (amortização)",
        "readjustment_installment": "Reajuste do empréstimo (parcela #{number})",
        "readjustment": "Reajuste do empréstimo",
    },
    "pt-PT": {
        "payments_suffix": "Pagamentos",
        "installment": "{loan} — Prestação #{number}",
        "installment_principal": "Prestação #{number} (capital)",
        "readjustment_installment": "Reajuste do empréstimo (prestação #{number})",
        "readjustment": "Reajuste do empréstimo",
    },
    "es": {
        "payments_suffix": "Pagos",
        "installment": "{loan} — Cuota #{number}",
        "installment_principal": "Cuota #{number} (capital)",
        "readjustment_installment": "Reajuste del préstamo (cuota #{number})",
        "readjustment": "Reajuste del préstamo",
    },
    "fr": {
        "payments_suffix": "Paiements",
        "installment": "{loan} — Échéance #{number}",
        "installment_principal": "Échéance #{number} (capital)",
        "readjustment_installment": "Réajustement du prêt (échéance #{number})",
        "readjustment": "Réajustement du prêt",
    },
    "de": {
        "payments_suffix": "Zahlungen",
        "installment": "{loan} — Rate #{number}",
        "installment_principal": "Rate #{number} (Tilgung)",
        "readjustment_installment": "Kreditanpassung (Rate #{number})",
        "readjustment": "Kreditanpassung",
    },
    "it": {
        "payments_suffix": "Pagamenti",
        "installment": "{loan} — Rata #{number}",
        "installment_principal": "Rata #{number} (capitale)",
        "readjustment_installment": "Adeguamento prestito (rata #{number})",
        "readjustment": "Adeguamento prestito",
    },
    "nl": {
        "payments_suffix": "Betalingen",
        "installment": "{loan} — Termijn #{number}",
        "installment_principal": "Termijn #{number} (aflossing)",
        "readjustment_installment": "Leningaanpassing (termijn #{number})",
        "readjustment": "Leningaanpassing",
    },
    "pl": {
        "payments_suffix": "Płatności",
        "installment": "{loan} — Rata #{number}",
        "installment_principal": "Rata #{number} (kapitał)",
        "readjustment_installment": "Waloryzacja kredytu (rata #{number})",
        "readjustment": "Waloryzacja kredytu",
    },
    "cs": {
        "payments_suffix": "Platby",
        "installment": "{loan} — Splátka #{number}",
        "installment_principal": "Splátka #{number} (jistina)",
        "readjustment_installment": "Úprava úvěru (splátka #{number})",
        "readjustment": "Úprava úvěru",
    },
    "sk": {
        "payments_suffix": "Platby",
        "installment": "{loan} — Splátka #{number}",
        "installment_principal": "Splátka #{number} (istina)",
        "readjustment_installment": "Úprava úveru (splátka #{number})",
        "readjustment": "Úprava úveru",
    },
    "hu": {
        "payments_suffix": "Befizetések",
        "installment": "{loan} — {number}. törlesztőrészlet",
        "installment_principal": "{number}. törlesztőrészlet (tőke)",
        "readjustment_installment": "Hitelkorrekció ({number}. törlesztőrészlet)",
        "readjustment": "Hitelkorrekció",
    },
    "el": {
        "payments_suffix": "Πληρωμές",
        "installment": "{loan} — Δόση #{number}",
        "installment_principal": "Δόση #{number} (κεφάλαιο)",
        "readjustment_installment": "Αναπροσαρμογή δανείου (δόση #{number})",
        "readjustment": "Αναπροσαρμογή δανείου",
    },
    "ru": {
        "payments_suffix": "Платежи",
        "installment": "{loan} — Платёж #{number}",
        "installment_principal": "Платёж #{number} (основной долг)",
        "readjustment_installment": "Корректировка кредита (платёж #{number})",
        "readjustment": "Корректировка кредита",
    },
    "uk": {
        "payments_suffix": "Платежі",
        "installment": "{loan} — Платіж #{number}",
        "installment_principal": "Платіж #{number} (тіло кредиту)",
        "readjustment_installment": "Коригування кредиту (платіж #{number})",
        "readjustment": "Коригування кредиту",
    },
    "he": {
        "payments_suffix": "תשלומים",
        "installment": "{loan} — תשלום #{number}",
        "installment_principal": "תשלום #{number} (קרן)",
        "readjustment_installment": "הצמדת הלוואה (תשלום #{number})",
        "readjustment": "הצמדת הלוואה",
    },
    "hi": {
        "payments_suffix": "भुगतान",
        "installment": "{loan} — किस्त #{number}",
        "installment_principal": "किस्त #{number} (मूलधन)",
        "readjustment_installment": "ऋण समायोजन (किस्त #{number})",
        "readjustment": "ऋण समायोजन",
    },
    "ja": {
        "payments_suffix": "返済",
        "installment": "{loan} — 第{number}回返済",
        "installment_principal": "第{number}回返済（元金）",
        "readjustment_installment": "ローン改定（第{number}回返済）",
        "readjustment": "ローン改定",
    },
    "zh-CN": {
        "payments_suffix": "还款",
        "installment": "{loan} — 第{number}期还款",
        "installment_principal": "第{number}期还款（本金）",
        "readjustment_installment": "贷款调整（第{number}期）",
        "readjustment": "贷款调整",
    },
    "zh-HK": {
        "payments_suffix": "還款",
        "installment": "{loan} — 第{number}期還款",
        "installment_principal": "第{number}期還款（本金）",
        "readjustment_installment": "貸款調整（第{number}期）",
        "readjustment": "貸款調整",
    },
}


def _bundle(language: Optional[str]) -> dict[str, str]:
    if not isinstance(language, str) or not language.strip():
        return _STRINGS["en"]
    normalized = language.strip().replace("_", "-")
    if normalized in _STRINGS:
        return _STRINGS[normalized]
    base = normalized.split("-", 1)[0]
    if base in _STRINGS:
        return _STRINGS[base]
    return _STRINGS["en"]


def default_payments_account_name(loan_name: str, language: Optional[str], max_length: int = 255) -> str:
    suffix = f" — {_bundle(language)['payments_suffix']}"
    return f"{loan_name[: max_length - len(suffix)]}{suffix}"


def installment_description(loan_name: str, number: int, language: Optional[str]) -> str:
    return _bundle(language)["installment"].format(loan=loan_name, number=number)


def installment_principal_description(number: int, language: Optional[str]) -> str:
    return _bundle(language)["installment_principal"].format(number=number)


def readjustment_description(number: Optional[int], language: Optional[str]) -> str:
    bundle = _bundle(language)
    if number is None:
        return bundle["readjustment"]
    return bundle["readjustment_installment"].format(number=number)


def _compile_installment_templates() -> tuple[tuple[str, str, str], ...]:
    templates: set[tuple[str, str, str]] = set()
    for bundle in _STRINGS.values():
        pattern = bundle["installment"]
        before_loan, rest = pattern.split("{loan}", 1)
        between, after_number = rest.split("{number}", 1)
        templates.add((before_loan, between, after_number))
    return tuple(templates)


_INSTALLMENT_TEMPLATES = _compile_installment_templates()


def is_generated_installment_description(
    description: Optional[str],
    loan_names: Iterable[str],
) -> bool:
    """Match an installment description produced by an earlier iteration (`source="manual"`)."""
    if not description:
        return False
    for loan_name in loan_names:
        if not loan_name:
            continue
        for before_loan, between, after_number in _INSTALLMENT_TEMPLATES:
            prefix = f"{before_loan}{loan_name}{between}"
            if not description.startswith(prefix):
                continue
            if after_number and not description.endswith(after_number):
                continue
            end = len(description) - len(after_number) if after_number else len(description)
            number = description[len(prefix):end]
            if number and number.isascii() and number.isdigit() and int(number) >= 1:
                return True
    return False
