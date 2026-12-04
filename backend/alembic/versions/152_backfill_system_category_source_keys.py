"""backfill canonical source_key on existing default system categories and groups (#466)

Default categories and groups used to identify themselves only by display name,
so renaming a seeded category (e.g. "Alimentação" -> "Fast Food") caused later
rule-pack or plugin installs to recreate the original system category as a
duplicate. Stamping the canonical key from `default_categories.json` into
`source_key` (keeping `source IS NULL` so defaults stay distinct from plugin
rows) preserves identity across renames.

Idempotent: skips rows that already carry a `source` or `source_key`, skips
non-system rows, and claims at most one row per `(workspace_id, key)` (visible
rows first, lowest id first) so pre-existing duplicates are never double-stamped.
Rows already renamed to a non-default name prior to revision 152 carry no
immutable identifier at revision 151 (name, icon, color and group are all
user-editable) and are deliberately left with `source_key IS NULL` rather than
guessed ambiguously.

Revision ID: 152
Revises: 151
"""

import unicodedata
from collections.abc import Callable
from typing import Optional

import sqlalchemy as sa
from sqlalchemy import Connection

from alembic import op

revision = "152"
down_revision = "151"
branch_labels = None
depends_on = None

# Frozen snapshot of `app/data/default_categories.json` names and aliases at
# revision 152. Kept local to this migration so replaying revision 152 always
# produces the same backfill even if runtime taxonomy names or aliases change.
_CATEGORY_NAMES_SNAPSHOT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("housing", (
        "Bydlení", "Bývanie", "Casa", "Habitação", "Housing", "Lakhatás", "Logement",
        "Mieszkanie", "Moradia", "Vivienda", "Wohnen", "Wonen", "Στέγαση", "Жильё", "Житло",
        "דיור", "आवास", "住居", "住房",
    )),
    ("food", (
        "Alimentación", "Alimentation & Restaurants", "Alimentação", "Cibo e Ristoranti",
        "Essen & Trinken", "Eten & Drinken", "Food & Dining", "Jedlo a reštaurácie", "Jedzenie",
        "Jídlo a restaurace", "Étkezés és éttermek", "Φαγητό & Εστίαση", "Їжа та ресторани",
        "Еда и рестораны", "אוכל ומסעדות", "भोजन और रेस्तरां", "食費・外食", "餐饮美食",
    )),
    ("transport", (
        "Doprava", "Közlekedés", "Transport", "Transporte", "Transportes", "Trasporti",
        "Μεταφορές", "Транспорт", "תחבורה", "परिवहन", "交通", "交通出行",
    )),
    ("groceries", (
        "Boodschappen", "Courses", "Groceries", "Lebensmittel", "Mercado", "Potraviny", "Spesa",
        "Supermercado", "Zakupy spożywcze", "Élelmiszer", "Σούπερ μάρκετ", "Продукти",
        "Продукты", "מכולת וסופר", "किराना", "日用买菜", "食料品",
    )),
    ("health", (
        "Egészség", "Gesundheit", "Gezondheid", "Health", "Salud", "Salute", "Santé", "Saúde",
        "Zdravie", "Zdraví", "Zdrowie", "Υγεία", "Здоров'я", "Здоровье", "בריאות", "स्वास्थ्य",
        "健康・医療", "医疗健康",
    )),
    ("leisure", (
        "Freizeit", "Lazer", "Leisure", "Loisirs", "Ocio", "Rozrywka", "Szabadidő",
        "Tempo Libero", "Volný čas", "Voľný čas", "Vrije tijd", "Ψυχαγωγία", "Дозвілля", "Досуг",
        "פנאי", "मनोरंजन", "休闲娱乐", "娯楽",
    )),
    ("subscriptions", (
        "Abbonamenti", "Abonnementen", "Abonnements", "Assinaturas", "Előfizetések",
        "Predplatné", "Předplatné", "Subscriptions", "Subscrições", "Subskrypcje",
        "Suscripciones", "Συνδρομές", "Подписки", "Підписки", "מנויים", "सदस्यता", "サブスクリプション",
        "订阅服务",
    )),
    ("education", (
        "Bildung", "Educación", "Educatie", "Education", "Educação", "Edukacja", "Istruzione",
        "Oktatás", "Vzdelávanie", "Vzdělávání", "Éducation", "Εκπαίδευση", "Образование",
        "Освіта", "חינוך", "शिक्षा", "教育", "教育学习",
    )),
    ("transfers", (
        "Overboekingen", "Prevody", "Przelewy", "Převody", "Transferencias", "Transfers",
        "Transferências", "Trasferimenti", "Umbuchungen", "Virements", "Átvezetések",
        "Μεταφορά κεφαλαίων", "Переводы", "Перекази", "העברות", "स्थानांतरण", "振替", "转账",
    )),
    ("investments", (
        "Befektetések", "Inversiones", "Investeringen", "Investice", "Investimenti",
        "Investimentos", "Investissements", "Investitionen", "Investments", "Investície",
        "Inwestycje", "Επενδύσεις", "Інвестиції", "Инвестиции", "השקעות", "निवेश", "投資", "投资理财",
    )),
    ("salary", (
        "Fizetés és bevételek", "Gehalt & Einnahmen", "Mzda a príjmy", "Mzda a příjmy",
        "Salaire & Revenus", "Salario e Ingresos", "Salaris & Inkomen", "Salary & Income",
        "Salário & Renda", "Salário & Rendimentos", "Stipendio e Entrate",
        "Wynagrodzenie i Przychody", "Μισθός & Εισοδήματα", "Зарплата и доходы",
        "Зарплата та доходи", "משכורת והכנסות", "वेतन और आय", "給与・収入", "薪资收入",
    )),
    ("shopping", (
        "Achats", "Compras", "Nákupy", "Shopping", "Vásárlás", "Winkelen", "Zakupy", "Αγορές",
        "Покупки", "קניות", "खरीदारी", "ショッピング", "购物消费",
    )),
    ("donations", (
        "Adományok", "Darowizny", "Dary", "Doações", "Donaciones", "Donaties", "Donations",
        "Donativos", "Donazioni", "Dons", "Spenden", "Δωρεές", "Пожертви", "Пожертвования",
        "תרומות", "दान", "公益捐赠", "寄付",
    )),
    ("personal_care", (
        "Cuidado Personal", "Cuidados Pessoais", "Cura Personale", "Higiena osobista",
        "Körperpflege", "Osobná starostlivosť", "Osobní péče", "Personal Care",
        "Persoonlijke verzorging", "Soins personnels", "Személyes ápolás", "Προσωπική φροντίδα",
        "Догляд за собою", "Уход за собой", "טיפוח אישי", "व्यक्तिगत देखभाल", "个人护理", "美容・ケア",
    )),
    ("taxes", (
        "Adók és díjak", "Belastingen & Heffingen", "Dane a poplatky", "Daně a poplatky",
        "Impostos & Taxas", "Impuestos y Tasas", "Impôts & Taxes", "Podatki i Opłaty",
        "Steuern & Gebühren", "Tasse e Imposte", "Taxes & Fees", "Φόροι & Τέλη",
        "Налоги и сборы", "Податки та збори", "מסים ועמלות", "कर और शुल्क", "税费", "税金・手数料",
    )),
    ("other", (
        "Altro", "Autres", "Egyéb", "Inne", "Ostatné", "Ostatní", "Other", "Otros", "Outros",
        "Overig", "Sonstiges", "Άλλα", "Інше", "Другое", "אחר", "अन्य", "その他", "其他",
    )),
)

_GROUP_NAMES_SNAPSHOT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("housing", (
        "Alojamiento", "Bydlení", "Bývanie", "Casa", "Habitação", "Housing", "Lakhatás",
        "Logement", "Mieszkanie", "Moradia", "Vivienda", "Wohnen", "Wonen", "Στέγαση", "Жильё",
        "Житло", "דיור", "आवास", "住居", "住房",
    )),
    ("food", (
        "Alimentación", "Alimentation & Restaurants", "Alimentação", "Cibo e Ristoranti",
        "Comida y Cena", "Essen & Trinken", "Eten & Drinken", "Food & Dining",
        "Jedlo a reštaurácie", "Jedzenie", "Jídlo a restaurace", "Étkezés és éttermek",
        "Φαγητό & Εστίαση", "Їжа та ресторани", "Еда и рестораны", "אוכל ומסעדות",
        "भोजन और रेस्तरां", "食費・外食", "餐饮美食",
    )),
    ("transport", (
        "Doprava", "Közlekedés", "Transport", "Transporte", "Transportes", "Trasporti",
        "Μεταφορές", "Транспорт", "תחבורה", "परिवहन", "交通", "交通出行",
    )),
    ("lifestyle", (
        "Estilo de Vida", "Levensstijl", "Lifestyle", "Stile di Vita", "Styl życia",
        "Style de vie", "Életmód", "Životní styl", "Životný štýl", "Τρόπος ζωής", "Образ жизни",
        "Спосіб життя", "אורח חיים", "जीवनशैली", "ライフスタイル", "生活方式",
    )),
    ("income", (
        "Bevételek", "Einkommen", "Entrate", "Income", "Ingresos", "Inkomen", "Przychody",
        "Príjmy", "Příjmy", "Renda", "Rendimentos", "Revenus", "Εισόδημα", "Доходи", "Доходы",
        "הכנסות", "आय", "収入", "收入",
    )),
    ("other", (
        "Altro", "Autres", "Egyéb", "Inne", "Ostatné", "Ostatní", "Other", "Otros", "Outros",
        "Overig", "Sonstiges", "Άλλα", "Інше", "Другое", "אחר", "अन्य", "その他", "其他",
    )),
)


def _normalize_name(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip().casefold()


def _build_lookup(snapshot: tuple[tuple[str, tuple[str, ...]], ...]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for key, variants in snapshot:
        for variant in variants:
            lookup.setdefault(_normalize_name(variant), key)
    return lookup


_CATEGORY_KEY_BY_NAME: dict[str, str] = _build_lookup(_CATEGORY_NAMES_SNAPSHOT)
_GROUP_KEY_BY_NAME: dict[str, str] = _build_lookup(_GROUP_NAMES_SNAPSHOT)


def _category_key_for_name(name: str) -> Optional[str]:
    return _CATEGORY_KEY_BY_NAME.get(_normalize_name(name))


def _group_key_for_name(name: str) -> Optional[str]:
    return _GROUP_KEY_BY_NAME.get(_normalize_name(name))


def _table(name: str) -> sa.TableClause:
    return sa.table(
        name,
        sa.column("id"),
        sa.column("workspace_id"),
        sa.column("name", sa.String),
        sa.column("is_system", sa.Boolean),
        sa.column("is_hidden", sa.Boolean),
        sa.column("source", sa.String),
        sa.column("source_key", sa.String),
    )


def _backfill_table(
    bind: Connection,
    table_name: str,
    key_for_name: Callable[[str], Optional[str]],
) -> int:
    tbl = _table(table_name)
    claimed = {
        (str(row.workspace_id), row.source_key)
        for row in bind.execute(
            sa.select(tbl.c.workspace_id, tbl.c.source_key).where(
                tbl.c.source.is_(None),
                tbl.c.source_key.is_not(None),
            )
        ).fetchall()
    }
    candidates = bind.execute(
        sa.select(tbl.c.id, tbl.c.workspace_id, tbl.c.name)
        .where(
            tbl.c.is_system.is_(True),
            tbl.c.source.is_(None),
            tbl.c.source_key.is_(None),
        )
        .order_by(tbl.c.is_hidden.asc(), tbl.c.id.asc())
    ).fetchall()
    updated = 0
    for row in candidates:
        key = key_for_name(row.name)
        if key is None:
            continue
        slot = (str(row.workspace_id), key)
        if slot in claimed:
            continue
        bind.execute(
            sa.update(tbl)
            .where(
                tbl.c.id == row.id,
                tbl.c.is_system.is_(True),
                tbl.c.source.is_(None),
                tbl.c.source_key.is_(None),
            )
            .values(source_key=key)
        )
        claimed.add(slot)
        updated += 1
    return updated


def backfill_system_source_keys(bind: Connection) -> tuple[int, int]:
    """Stamp `source_key` on existing system categories and category groups.

    Returns `(categories_updated, groups_updated)`.
    """
    categories_updated = _backfill_table(bind, "categories", _category_key_for_name)
    groups_updated = _backfill_table(bind, "category_groups", _group_key_for_name)
    return categories_updated, groups_updated


def clear_system_source_keys(bind: Connection) -> None:
    """Remove `source_key` from system defaults (`source IS NULL`), leaving plugins untouched."""
    for table_name in ("categories", "category_groups"):
        tbl = _table(table_name)
        bind.execute(
            sa.update(tbl)
            .where(
                tbl.c.is_system.is_(True),
                tbl.c.source.is_(None),
                tbl.c.source_key.is_not(None),
            )
            .values(source_key=None)
        )


def upgrade() -> None:
    backfill_system_source_keys(op.get_bind())


def downgrade() -> None:
    clear_system_source_keys(op.get_bind())
