"""A statement file holding U+0000 imports without it (board task #1135).

Postgres refuses U+0000 in text, and since #2544 the API answers 422 to a body
that holds one. A bank export with a stray NUL byte passed the preview with the
NUL inside and then had the whole import refused, so the file could not be
imported without editing it by hand. The parsers now drop it.
"""

import io
import zipfile

import pytest
from httpx import AsyncClient

from app.models.account import Account
from app.services.import_service import parse_import_file

DIRTY_CSV = (
    b"data,descricao,valor\n"
    b'10/02/2026,Mercado\x00 Sujo,"-10,50"\n'
    b'11/02/2026,Padaria,"-3,20"\n'
)

DIRTY_OFX = b"""OFXHEADER:100
DATA:OFXSGML
VERSION:102
SECURITY:NONE
ENCODING:USASCII
CHARSET:1252
COMPRESSION:NONE
OLDFILEUID:NONE
NEWFILEUID:NONE

<OFX><BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>
<STMTRS><CURDEF>BRL<BANKACCTFROM><BANKID>1<ACCTID>2<ACCTTYPE>CHECKING</BANKACCTFROM>
<BANKTRANLIST><DTSTART>20260201<DTEND>20260228
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260210<TRNAMT>-10.50<FITID>A1\x00<NAME>Mercado\x00 Sujo<MEMO>Compra\x00 no mercado</STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>0<DTASOF>20260228</LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""


def _xlsx(rows: list[list[str | list[str]]], shared: bool, phonetic: str = "") -> bytes:
    """One sheet; cells as shared strings or inline strings, values already XML-safe.

    A cell given as a list is written as rich text, one `<r>` run per item,
    followed by a phonetic run (`<rPh>`) when ``phonetic`` is given.
    """
    strings: list[str] = []
    row_xml = []
    for r_idx, row in enumerate(rows, start=1):
        cells = []
        for c_idx, cell in enumerate(row):
            if isinstance(cell, list):
                val = "".join(f"<r><t>{run}</t></r>" for run in cell)
                if phonetic:
                    val += f'<rPh sb="0" eb="1"><t>{phonetic}</t></rPh>'
            else:
                val = f"<t>{cell}</t>"
            ref = f"{chr(65 + c_idx)}{r_idx}"
            if shared:
                strings.append(val)
                cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is>{val}</is></c>')
        row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{main_ns}">'
            f"<sheetData>{''.join(row_xml)}</sheetData></worksheet>",
        )
        if shared:
            si = "".join(f"<si>{s}</si>" for s in strings)
            zf.writestr(
                "xl/sharedStrings.xml",
                f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{main_ns}">{si}</sst>',
            )
    return buf.getvalue()


def test_csv_preview_drops_the_nul_and_keeps_every_row():
    parsed = parse_import_file(DIRTY_CSV, "extrato.csv")

    assert [t.description for t in parsed.transactions] == ["Mercado Sujo", "Padaria"]
    assert parsed.failed_rows == []


def test_a_nul_in_the_csv_header_still_maps_the_column():
    content = b"data,descri\x00cao,valor\n10/02/2026,Padaria,-3.20\n"

    parsed = parse_import_file(content, "extrato.csv")

    assert parsed.csv_columns == ["data", "descricao", "valor"]
    assert [t.description for t in parsed.transactions] == ["Padaria"]


def test_ofx_drops_the_nul_from_name_memo_and_fitid():
    [row] = parse_import_file(DIRTY_OFX, "extrato.ofx").transactions

    assert (row.description, row.payee_raw, row.external_id) == (
        "Compra no mercado", "Mercado Sujo", "A1",
    )


def test_qif_drops_the_nul():
    content = b"!Type:Bank\nD02/10/2026\nT-10.50\nPMercado\x00 Sujo\n^\n"

    [row] = parse_import_file(content, "extrato.qif").transactions

    assert (row.description, row.payee_raw) == ("Mercado Sujo", "Mercado Sujo")


@pytest.mark.parametrize("shared", [True, False], ids=["shared strings", "inline strings"])
def test_xlsx_reads_excel_escapes_and_drops_an_escaped_nul(shared: bool):
    # XML cannot hold U+0000, so Excel writes it as _x0000_ (and any other
    # character XML forbids as _xHHHH_; _x005F_ escapes the underscore itself).
    content = _xlsx([
        ["Date", "Descri_x00E7__x0000_ao", "Amount"],
        ["2026-02-10", "Mercado_x0000_ Sujo", "-10.50"],
        ["2026-02-11", "Code _x005F_x0000_ kept", "-3.20"],
    ], shared=shared)

    parsed = parse_import_file(content, "extrato.xlsx")

    assert parsed.csv_columns == ["Date", "Descriçao", "Amount"]
    assert [t.description for t in parsed.transactions] == ["Mercado Sujo", "Code _x0000_ kept"]


@pytest.mark.parametrize("shared", [True, False], ids=["shared strings", "inline strings"])
def test_xlsx_reads_each_rich_text_run_on_its_own(shared: bool):
    # Every <t> is its own value: two runs ending "_x00" and starting "00_"
    # are not an escape once joined.
    content = _xlsx([
        ["Date", "Description", "Amount"],
        ["2026-02-10", ["Code _x00", "00_ kept"], "-10.50"],
        ["2026-02-11", ["Mercado_x0000_", " Sujo"], "-3.20"],
    ], shared=shared)

    parsed = parse_import_file(content, "extrato.xlsx")

    assert [t.description for t in parsed.transactions] == ["Code _x0000_ kept", "Mercado Sujo"]


@pytest.mark.parametrize("shared", [True, False], ids=["shared strings", "inline strings"])
def test_xlsx_joins_a_surrogate_pair_and_keeps_a_lone_surrogate_escape(shared: bool):
    # A lone surrogate has no UTF-8 form, so decoding it would make the whole
    # preview fail; a high and low pair is one character.
    content = _xlsx([
        ["Date", "Description", "Amount"],
        ["2026-02-10", "Festa _xD83D__xDE00_", "-10.50"],
        ["2026-02-11", "Broken _xD800_ text", "-3.20"],
    ], shared=shared)

    parsed = parse_import_file(content, "extrato.xlsx")

    assert [t.description for t in parsed.transactions] == ["Festa \U0001F600", "Broken _xD800_ text"]


@pytest.mark.asyncio
async def test_a_csv_with_a_nul_previews_clean_and_imports_whole(
    client: AsyncClient, auth_headers, test_account: Account
):
    preview = await client.post(
        "/api/transactions/import/preview",
        headers=auth_headers,
        files={"file": ("extrato.csv", DIRTY_CSV, "text/csv")},
    )
    assert preview.status_code == 200
    rows = preview.json()["transactions"]
    assert [r["description"] for r in rows] == ["Mercado Sujo", "Padaria"]

    imported = await client.post(
        "/api/transactions/import",
        headers=auth_headers,
        json={"account_id": str(test_account.id), "transactions": rows, "filename": "extrato.csv"},
    )
    assert imported.status_code == 201, imported.text
    assert imported.json()["imported"] == 2


@pytest.mark.parametrize("shared", [True, False], ids=["shared strings", "inline strings"])
def test_xlsx_reads_only_lowercase_escape_markers(shared: bool):
    # ST_Xstring's marker is "_x"; an uppercase "_X0041_" is plain text,
    # with or without a real escape beside it.
    content = _xlsx([
        ["Date", "Description", "Amount"],
        ["2026-02-10", "Ref _X0041_", "-10.50"],
        ["2026-02-11", "Ref _X0041_ _x0041_", "-3.20"],
    ], shared=shared)

    parsed = parse_import_file(content, "extrato.xlsx")

    assert [t.description for t in parsed.transactions] == ["Ref _X0041_", "Ref _X0041_ A"]


@pytest.mark.parametrize("shared", [True, False], ids=["shared strings", "inline strings"])
def test_xlsx_leaves_out_the_phonetic_reading(shared: bool):
    content = _xlsx([
        ["Date", "Description", "Amount"],
        ["2026-02-10", ["Tokyo"], "-10.50"],
    ], shared=shared, phonetic="トウキョウ")

    parsed = parse_import_file(content, "extrato.xlsx")

    assert [t.description for t in parsed.transactions] == ["Tokyo"]
