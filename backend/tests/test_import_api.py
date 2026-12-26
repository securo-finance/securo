import io
import json
import uuid
import zipfile
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction


@pytest.mark.asyncio
async def test_preview_csv_import(client: AsyncClient, auth_headers, test_account):
    csv_content = b"data,descricao,valor\n10/02/2026,UBER TRIP,-25.50\n12/02/2026,PIX RECEBIDO,150.00\n"
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", csv_content, "text/csv")},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["detected_format"] == "csv"
    assert len(data["transactions"]) == 2
    assert data["transactions"][0]["description"] == "UBER TRIP"
    assert data["transactions"][0]["type"] == "debit"
    assert data["transactions"][1]["type"] == "credit"


@pytest.mark.asyncio
async def test_preview_csv_import_latin1(client: AsyncClient, auth_headers, test_account):
    """Excel's plain "CSV" and many bank exports are Windows-1252/Latin-1, not UTF-8."""
    csv_content = "data,descricao,valor\n10/02/2026,PADARIA SÃO JOÃO,-25.50\n".encode("cp1252")
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", csv_content, "text/csv")},
    )
    assert response.status_code == 200
    assert response.json()["transactions"][0]["description"] == "PADARIA SÃO JOÃO"


@pytest.mark.asyncio
async def test_preview_csv_import_cp1252_dash_and_euro(client: AsyncClient, auth_headers, test_account):
    """Windows-1252 bytes 0x96 (en dash) and 0x80 (euro sign) keep their meaning."""
    csv_content = b"data,descricao,valor\n10/02/2026,CAFE 3\x80,\x9625.50\n"
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", csv_content, "text/csv")},
    )
    assert response.status_code == 200
    transaction = response.json()["transactions"][0]
    assert transaction["description"] == "CAFE 3\u20ac"
    assert transaction["type"] == "debit"


@pytest.mark.asyncio
async def test_preview_csv_returns_columns(client: AsyncClient, auth_headers, test_account):
    """The preview response exposes the CSV header columns for the mapping UI."""
    csv_content = b"Posted On,Memo Line,Movement\n2026-01-10,COFFEE,-12.50\n"
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("bank.csv", csv_content, "text/csv")},
        data={"column_mapping": json.dumps({
            "date": "Posted On",
            "description": "Memo Line",
            "amount": "Movement",
        })},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["csv_columns"] == ["Posted On", "Memo Line", "Movement"]
    assert len(data["transactions"]) == 1
    assert data["transactions"][0]["description"] == "COFFEE"
    assert data["transactions"][0]["amount"] == "12.50"


@pytest.mark.asyncio
async def test_preview_csv_with_column_mapping(client: AsyncClient, auth_headers, test_account):
    """A CSV with non-standard headers parses once columns are mapped."""
    csv_content = b"transaction_date,details,value\n15/02/2026,GROCERY STORE,-80.00\n"
    # Without a mapping the description column can't be auto-detected: the
    # preview soft-fails (200) with a parse_error and no transactions.
    fail = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("export.csv", csv_content, "text/csv")},
    )
    assert fail.status_code == 200
    assert fail.json()["parse_error"]
    assert fail.json()["transactions"] == []

    # With a mapping it parses successfully.
    ok = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("export.csv", csv_content, "text/csv")},
        data={"column_mapping": json.dumps({
            "date": "transaction_date",
            "description": "details",
            "amount": "value",
        })},
    )
    assert ok.status_code == 200
    data = ok.json()
    assert len(data["transactions"]) == 1
    assert data["transactions"][0]["description"] == "GROCERY STORE"
    assert data["transactions"][0]["type"] == "debit"


@pytest.mark.asyncio
async def test_preview_invalid_column_mapping_json(client: AsyncClient, auth_headers, test_account):
    """A malformed column_mapping payload returns a 400 instead of a 500."""
    csv_content = b"date,description,amount\n2026-01-10,X,-1.00\n"
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("export.csv", csv_content, "text/csv")},
        data={"column_mapping": "{not valid json"},
    )
    assert response.status_code == 400
    assert "column_mapping" in response.json()["detail"]


@pytest.mark.asyncio
async def test_preview_unrecognized_csv_soft_fails_with_columns(
    client: AsyncClient, auth_headers, test_account
):
    """A CSV whose columns can't be auto-detected returns a soft failure (200)
    with the detected columns, so the UI can offer column mapping."""
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("bad.csv", b"col1,col2,col3\na,b,c\n", "text/csv")},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["detected_format"] == "csv"
    assert data["transactions"] == []
    assert data["csv_columns"] == ["col1", "col2", "col3"]
    assert data["parse_error"]  # must not be empty


@pytest.mark.asyncio
async def test_preview_unrecognized_csv_parse_error_is_specific(
    client: AsyncClient, auth_headers, test_account
):
    """The parse_error should tell the user what columns were found and what is expected."""
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("bad.csv", b"foo,bar,baz\n1,2,3\n", "text/csv")},
    )
    assert response.status_code == 200
    parse_error = response.json()["parse_error"]
    # Should mention what columns were found in the file
    assert "foo" in parse_error
    # Should mention what columns are expected
    assert "date" in parse_error and "description" in parse_error and "amount" in parse_error


@pytest.mark.asyncio
async def test_import_transactions(
    client: AsyncClient, auth_headers, test_account: Account
):
    response = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {
                    "description": "UBER TRIP",
                    "amount": "25.50",
                    "date": "2026-02-10",
                    "type": "debit",
                },
                {
                    "description": "PIX RECEBIDO",
                    "amount": "150.00",
                    "date": "2026-02-15",
                    "type": "credit",
                },
            ],
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["imported"] == 2


@pytest.mark.asyncio
async def test_import_to_invalid_account(client: AsyncClient, auth_headers, test_account):
    response = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": "00000000-0000-0000-0000-000000000000",
            "transactions": [
                {
                    "description": "Test",
                    "amount": "10.00",
                    "date": "2026-02-20",
                    "type": "debit",
                },
            ],
        },
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_import_unauthenticated(client: AsyncClient, clean_db):
    response = await client.post(
        "/api/transactions/import/preview",
        files={"file": ("test.csv", b"a,b,c", "text/csv")},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_import_creates_log(client: AsyncClient, auth_headers, test_account: Account):
    response = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {"description": "UBER TRIP", "amount": "25.50", "date": "2026-02-10", "type": "debit"},
                {"description": "PIX RECEBIDO", "amount": "150.00", "date": "2026-02-15", "type": "credit"},
            ],
            "filename": "extrato.csv",
            "detected_format": "csv",
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["imported"] == 2
    assert "import_log_id" in data


@pytest.mark.asyncio
@pytest.mark.parametrize("amounts,expected", [
    # Unsigned: the words decide. Income 5000, spending 1500 + 400 = 1900.
    (("5000,00", "1500,00", "400,00"), {"Salario": ("credit", 5000), "Aluguel": ("debit", 1500), "Mercado": ("debit", 400)}),
    # Signed: the sign decides, so the 400 marked "Débito" is a refund.
    (("5000,00", "-1500,00", "400,00"), {"Salario": ("credit", 5000), "Aluguel": ("debit", 1500), "Mercado": ("credit", 400)}),
])
async def test_portuguese_type_words_reach_the_stored_rows(
    client: AsyncClient, session: AsyncSession, auth_headers, test_account: Account, amounts, expected,
):
    """The rows stored by the import are the ones its preview showed."""
    salary, rent, groceries = amounts
    csv_content = (
        "Data;Descrição;Valor;Tipo\n"
        f"05/11/2026;Salario;{salary};Crédito\n"
        f"06/11/2026;Aluguel;{rent};Débito\n"
        f"07/11/2026;Mercado;{groceries};Débito\n"
    )
    preview = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert preview.status_code == 200
    rows = preview.json()["transactions"]
    assert {r["description"]: (r["type"], Decimal(r["amount"])) for r in rows} == expected

    imported = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={"account_id": str(test_account.id), "transactions": rows, "filename": "extrato.csv", "detected_format": "csv"},
    )
    assert imported.status_code == 201
    assert imported.json()["imported"] == 3
    stored = (await session.execute(
        select(Transaction).where(Transaction.account_id == test_account.id)
    )).scalars().all()
    assert {t.description: (t.type, t.amount) for t in stored} == expected


@pytest.mark.asyncio
async def test_import_csv_with_duplicate_detection_disabled_allows_reimport(
    client: AsyncClient, auth_headers, test_account: Account,
):
    payload = {
        "account_id": str(test_account.id),
        "transactions": [
            {"description": "REPEATED CSV", "amount": "10.00", "date": "2026-03-01", "type": "debit"},
        ],
        "filename": "repeated.csv",
        "detected_format": "csv",
        "detect_duplicates": False,
    }

    first = await client.post("/api/transactions/import", headers=auth_headers, json=payload)
    assert first.status_code == 201
    assert first.json()["imported"] == 1
    assert first.json()["skipped"] == 0

    second = await client.post("/api/transactions/import", headers=auth_headers, json=payload)
    assert second.status_code == 201
    assert second.json()["imported"] == 1
    assert second.json()["skipped"] == 0


@pytest.mark.asyncio
async def test_list_import_logs(client: AsyncClient, auth_headers, test_account: Account):
    # Create an import first
    await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {"description": "TEST TXN", "amount": "10.00", "date": "2026-02-20", "type": "debit"},
            ],
            "filename": "test.csv",
            "detected_format": "csv",
        },
    )

    response = await client.get("/api/import-logs", headers=auth_headers)
    assert response.status_code == 200
    logs = response.json()
    assert len(logs) >= 1
    log = logs[0]
    assert log["filename"] == "test.csv"
    assert log["format"] == "csv"
    assert log["transaction_count"] == 1


@pytest.mark.asyncio
async def test_list_import_logs_returns_account_currency(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Totals are in the account's currency, not the user's display one (#881)."""
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    test_workspace.default_currency = "USD"
    eur_account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Euro Account",
        type="checking",
        balance=0,
        currency="EUR",
    )
    session.add(eur_account)
    await session.commit()

    resp = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(eur_account.id),
            "transactions": [
                {"description": "EUR TXN", "amount": "25.00", "date": "2026-02-20", "type": "debit"},
            ],
            "filename": "eur.csv",
            "detected_format": "csv",
        },
    )
    assert resp.status_code == 201

    logs = (await client.get("/api/import-logs", headers=auth_headers)).json()
    log = next(entry for entry in logs if entry["filename"] == "eur.csv")
    assert log["account_currency"] == "EUR"
    assert log["account_name"] == "Euro Account"
    assert float(log["total_debit"]) == 25.0


@pytest.mark.asyncio
async def test_delete_import_log(client: AsyncClient, auth_headers, test_account: Account):
    # Create an import
    resp = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {"description": "TO DELETE", "amount": "50.00", "date": "2026-02-20", "type": "debit"},
            ],
            "filename": "delete_me.csv",
            "detected_format": "csv",
        },
    )
    import_log_id = resp.json()["import_log_id"]

    # Delete it
    delete_resp = await client.delete(f"/api/import-logs/{import_log_id}", headers=auth_headers)
    assert delete_resp.status_code == 204

    # Verify it's gone
    logs_resp = await client.get("/api/import-logs", headers=auth_headers)
    log_ids = [entry["id"] for entry in logs_resp.json()]
    assert import_log_id not in log_ids


async def test_preview_returns_suggested_categories(
    client: AsyncClient, auth_headers, test_account, test_categories, test_rules
):
    csv_content = b"data,descricao,valor\n10/02/2026,UBER TRIP,-25.50\n12/02/2026,UNKNOWN TX,150.00\n"
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", csv_content, "text/csv")},
    )
    assert response.status_code == 200
    data = response.json()
    txns = data["transactions"]
    assert len(txns) == 2

    uber = txns[0]
    assert uber["description"] == "UBER TRIP"
    assert uber["suggested_category_id"] == str(test_categories[1].id)
    assert uber["suggested_category_name"] == "Transporte"

    unknown = txns[1]
    assert unknown["description"] == "UNKNOWN TX"
    assert unknown["suggested_category_id"] is None
    assert unknown["suggested_category_name"] is None


async def test_preview_uses_csv_category_as_default(
    client: AsyncClient, auth_headers, test_categories
):
    csv_content = (
        "data,descricao,valor,categoria\n"
        "10/02/2026,COMPRA QUALQUER,-25.50,Alimenta\u00e7\u00e3o\n"
    ).encode("utf-8")

    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", csv_content, "text/csv")},
    )

    assert response.status_code == 200
    txn = response.json()["transactions"][0]
    assert txn["suggested_category_id"] == str(test_categories[0].id)
    assert txn["suggested_category_name"] == "Alimenta\u00e7\u00e3o"


async def test_preview_rule_overrides_csv_category_default(
    client: AsyncClient, auth_headers, test_categories, test_rules
):
    csv_content = (
        "data,descricao,valor,categoria\n"
        "10/02/2026,UBER TRIP,-25.50,Alimenta\u00e7\u00e3o\n"
    ).encode("utf-8")

    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", csv_content, "text/csv")},
    )

    assert response.status_code == 200
    txn = response.json()["transactions"][0]
    assert txn["suggested_category_id"] == str(test_categories[1].id)
    assert txn["suggested_category_name"] == "Transporte"


async def test_import_with_excluded_transactions(
    client: AsyncClient, auth_headers, test_account: Account
):
    response = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {
                    "description": "INCLUDED",
                    "amount": "25.50",
                    "date": "2026-02-10",
                    "type": "debit",
                    "excluded": False,
                },
                {
                    "description": "EXCLUDED",
                    "amount": "100.00",
                    "date": "2026-02-11",
                    "type": "debit",
                    "excluded": True,
                },
                {
                    "description": "ALSO_INCLUDED",
                    "amount": "50.00",
                    "date": "2026-02-12",
                    "type": "credit",
                    "excluded": False,
                },
            ],
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["imported"] == 2
    assert data["excluded"] == 1
    assert data["skipped"] == 0


async def test_import_with_category_override(
    client: AsyncClient,
    auth_headers,
    test_account: Account,
    test_categories: list,
    test_rules,
    session: AsyncSession,
):
    override_cat_id = str(test_categories[0].id)
    response = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {
                    "description": "UBER EXPLICIT OVERRIDE",
                    "amount": "25.50",
                    "date": "2026-02-10",
                    "type": "debit",
                    "category_id": override_cat_id,
                },
            ],
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["imported"] == 1

    import_log_id = data["import_log_id"]
    logs_resp = await client.get("/api/import-logs", headers=auth_headers)
    log = next(entry for entry in logs_resp.json() if entry["id"] == import_log_id)
    assert log["transaction_count"] == 1

    result = await session.execute(
        select(Transaction).where(
            Transaction.import_id == uuid.UUID(import_log_id),
        )
    )
    imported = result.scalar_one()
    assert imported.category_id == test_categories[0].id


async def test_import_rule_overrides_csv_category_default(
    client: AsyncClient,
    auth_headers,
    test_account: Account,
    test_categories: list,
    test_rules,
    session: AsyncSession,
):
    response = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {
                    "description": "UBER CSV DEFAULT",
                    "amount": "25.50",
                    "date": "2026-02-11",
                    "type": "debit",
                    "category_name": test_categories[0].name,
                },
            ],
        },
    )

    assert response.status_code == 201
    import_log_id = uuid.UUID(response.json()["import_log_id"])
    result = await session.execute(
        select(Transaction).where(Transaction.import_id == import_log_id)
    )
    imported = result.scalar_one()
    assert imported.category_id == test_categories[1].id


async def test_import_uses_csv_category_when_no_rule_matches(
    client: AsyncClient,
    auth_headers,
    test_account: Account,
    test_categories: list,
    test_rules,
    session: AsyncSession,
):
    response = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "transactions": [
                {
                    "description": "NO MATCH CSV DEFAULT",
                    "amount": "25.50",
                    "date": "2026-02-12",
                    "type": "debit",
                    "category_name": test_categories[0].name,
                },
            ],
        },
    )

    assert response.status_code == 201
    import_log_id = uuid.UUID(response.json()["import_log_id"])
    result = await session.execute(
        select(Transaction).where(Transaction.import_id == import_log_id)
    )
    imported = result.scalar_one()
    assert imported.category_id == test_categories[0].id


def _build_xlsx(rows: list[list[str]]) -> bytes:
    """Create a minimal single-sheet .xlsx archive with inline strings."""
    buf = io.BytesIO()
    row_xml = []
    for r_idx, row in enumerate(rows, start=1):
        cells = "".join(
            f'<c r="{chr(65 + c_idx)}{r_idx}" t="inlineStr"><is><t>{val}</t></is></c>'
            for c_idx, val in enumerate(row)
        )
        row_xml.append(f'<row r="{r_idx}">{cells}</row>')
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{''.join(row_xml)}</sheetData>"
            "</worksheet>",
        )
    return buf.getvalue()


@pytest.mark.asyncio
async def test_preview_xlsx_import(client: AsyncClient, auth_headers, test_account):
    xlsx_content = _build_xlsx([
        ["Date", "Description", "Amount"],
        ["2026-02-10", "UBER TRIP", "-25.50"],
        ["2026-02-12", "SALARY", "1500.00"],
    ])
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={
            "file": (
                "statement.xlsx",
                xlsx_content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["detected_format"] == "xlsx"
    assert data["parse_error"] is None
    assert data["csv_columns"] == ["Date", "Description", "Amount"]
    assert len(data["transactions"]) == 2
    assert data["transactions"][0]["description"] == "UBER TRIP"
    assert data["transactions"][0]["type"] == "debit"
    assert data["transactions"][1]["description"] == "SALARY"
    assert data["transactions"][1]["type"] == "credit"


@pytest.mark.asyncio
async def test_preview_xlsx_unmapped_columns_returns_soft_error_and_supports_mapping(
    client: AsyncClient, auth_headers, test_account
):
    xlsx_content = _build_xlsx([
        ["When", "What", "How Much"],
        ["2026-02-10", "COFFEE SHOP", "-4.75"],
    ])
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    first = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("custom.xlsx", xlsx_content, mime)},
    )
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["detected_format"] == "xlsx"
    assert first_data["transactions"] == []
    assert first_data["csv_columns"] == ["When", "What", "How Much"]
    assert first_data["parse_error"]

    mapped = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("custom.xlsx", xlsx_content, mime)},
        data={
            "column_mapping": json.dumps(
                {"date": "When", "description": "What", "amount": "How Much"}
            )
        },
    )
    assert mapped.status_code == 200
    mapped_data = mapped.json()
    assert mapped_data["detected_format"] == "xlsx"
    assert mapped_data["parse_error"] is None
    assert len(mapped_data["transactions"]) == 1
    assert mapped_data["transactions"][0]["description"] == "COFFEE SHOP"


@pytest.mark.asyncio
async def test_preview_legacy_xls_returns_clear_400_error(
    client: AsyncClient, auth_headers, test_account
):
    ole2_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
    response = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("legacy.xls", ole2_bytes, "application/vnd.ms-excel")},
    )
    assert response.status_code == 400
    assert "Legacy .xls" in response.json()["detail"]


@pytest.mark.asyncio
async def test_import_xlsx_with_duplicate_detection_disabled_allows_reimport(
    client: AsyncClient, auth_headers, test_account: Account
):
    payload = {
        "account_id": str(test_account.id),
        "transactions": [
            {"description": "REPEATED XLSX", "amount": "19.99", "date": "2026-03-01", "type": "debit"},
        ],
        "filename": "repeated.xlsx",
        "detected_format": "xlsx",
        "detect_duplicates": False,
    }

    first = await client.post("/api/transactions/import", headers=auth_headers, json=payload)
    assert first.status_code == 201
    assert first.json()["imported"] == 1
    assert first.json()["skipped"] == 0

    second = await client.post("/api/transactions/import", headers=auth_headers, json=payload)
    assert second.status_code == 201
    assert second.json()["imported"] == 1
    assert second.json()["skipped"] == 0

    logs = await client.get("/api/import-logs", headers=auth_headers)
    assert logs.status_code == 200
    assert any(
        log["filename"] == "repeated.xlsx" and log["format"] == "xlsx"
        for log in logs.json()
    )
