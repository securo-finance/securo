import io
import uuid
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.user import User
from app.services.import_service import (
    _preprocess_ofx,
    detect_csv_columns,
    detect_xlsx_columns,
    parse_csv,
    parse_xlsx,
    parse_ofx,
    parse_qif,
    parse_camt,
    import_transactions,
)


class _RateProviderFactoryStub:
    """Keep import tests' rate stub while the service builds providers per call."""

    def __init__(self):
        self.name = "test"
        self.fetch_latest = AsyncMock(return_value={})
        self.fetch_historical = AsyncMock(return_value={})

    def __call__(self, _settings):
        return self


class TestParseCsv:
    """Tests for the parse_csv function."""

    def test_parse_csv(self):
        """Parse a valid CSV with localized columns (data, descricao, valor)."""
        csv_content = (
            "data,descricao,valor\n"
            "10/02/2026,UBER TRIP,-25.50\n"
            "12/02/2026,IFOOD RESTAURANTE,-45.00\n"
            "05/02/2026,SALARIO FEV,8000.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 3

        # First transaction: UBER TRIP (debit because negative)
        assert transactions[0].description == "UBER TRIP"
        assert transactions[0].amount == Decimal("25.50")
        assert transactions[0].date == date(2026, 2, 10)
        assert transactions[0].type == "debit"

        # Second transaction: IFOOD (debit)
        assert transactions[1].description == "IFOOD RESTAURANTE"
        assert transactions[1].amount == Decimal("45.00")
        assert transactions[1].date == date(2026, 2, 12)
        assert transactions[1].type == "debit"

        # Third transaction: SALARIO (credit because positive)
        assert transactions[2].description == "SALARIO FEV"
        assert transactions[2].amount == Decimal("8000.00")
        assert transactions[2].date == date(2026, 2, 5)
        assert transactions[2].type == "credit"

    def test_parse_csv_english(self):
        """Parse a CSV with English column headers (date, description, amount)."""
        csv_content = (
            "date,description,amount\n"
            "2026-02-10,GROCERY STORE,-120.50\n"
            "2026-02-15,SALARY PAYMENT,5000.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2

        assert transactions[0].description == "GROCERY STORE"
        assert transactions[0].amount == Decimal("120.50")
        assert transactions[0].date == date(2026, 2, 10)
        assert transactions[0].type == "debit"

        assert transactions[1].description == "SALARY PAYMENT"
        assert transactions[1].amount == Decimal("5000.00")
        assert transactions[1].date == date(2026, 2, 15)
        assert transactions[1].type == "credit"

    def test_parse_csv_date_with_time(self):
        """Bank exports such as Revolut's put a time after the date."""
        csv_content = (
            "date,description,amount\n"
            "2024-01-16 09:12:40,Tesco,-23.45\n"
            "2024-01-17T08:00:01,Top-Up,500.00\n"
        )
        transactions, failed = parse_csv(csv_content.encode("utf-8"))

        assert failed == []
        assert [t.date for t in transactions] == [date(2024, 1, 16), date(2024, 1, 17)]

        csv_content = "date,description,amount\n01/15/2024 13:45,A,-1\n02/03/2024 09:00,B,-2\n"
        transactions, failed = parse_csv(csv_content.encode("utf-8"))

        assert failed == []
        assert [t.date for t in transactions] == [date(2024, 1, 15), date(2024, 2, 3)]

    def test_parse_csv_invalid_columns(self):
        """CSV with unrecognized column names should raise ValueError with found and expected columns."""
        csv_content = (
            "col_a,col_b,col_c\n"
            "foo,bar,baz\n"
        )
        with pytest.raises(ValueError, match="Found: col_a, col_b, col_c") as exc_info:
            parse_csv(csv_content.encode("utf-8"))
        # Should also tell the user what columns are expected
        assert "date" in str(exc_info.value)
        assert "description" in str(exc_info.value)

    def test_parse_csv_brl_amounts(self):
        """CSV with R$ prefix and comma-as-decimal amounts should be parsed correctly.

        When amounts use comma as decimal separator, CSV values must be quoted
        to avoid conflict with the comma column delimiter.
        """
        csv_content = (
            'data,descricao,valor\n'
            '10/02/2026,MERCADO LIVRE,"R$ -150,99"\n'
            '11/02/2026,PIX RECEBIDO,"R$ 200,00"\n'
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2

        # R$ -150,99 -> strip R$ -> -150,99 -> comma becomes dot -> -150.99 -> abs = 150.99
        assert transactions[0].description == "MERCADO LIVRE"
        assert transactions[0].amount == Decimal("150.99")
        assert transactions[0].type == "debit"

        # R$ 200,00 -> 200.00
        assert transactions[1].description == "PIX RECEBIDO"
        assert transactions[1].amount == Decimal("200.00")
        assert transactions[1].type == "credit"

    def test_parse_csv_with_bom(self):
        """CSV encoded with UTF-8 BOM should be parsed correctly."""
        # Encode with utf-8-sig which prepends BOM bytes; parse_csv decodes with utf-8-sig
        csv_content = "date,description,amount\n2026-01-15,TEST TRANSACTION,-50.00\n"
        transactions, _ = parse_csv(csv_content.encode("utf-8-sig"))

        assert len(transactions) == 1
        assert transactions[0].description == "TEST TRANSACTION"
        assert transactions[0].amount == Decimal("50.00")

    def test_parse_csv_skips_invalid_dates(self):
        """Rows with unparseable dates should be silently skipped."""
        csv_content = (
            "date,description,amount\n"
            "not-a-date,BAD ROW,-10.00\n"
            "2026-02-20,GOOD ROW,-30.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 1
        assert transactions[0].description == "GOOD ROW"

    def test_parse_csv_skips_invalid_amounts(self):
        """Rows with unparseable amounts should be silently skipped."""
        csv_content = (
            "date,description,amount\n"
            "2026-02-20,BAD AMOUNT,abc\n"
            "2026-02-21,GOOD AMOUNT,-75.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 1
        assert transactions[0].description == "GOOD AMOUNT"

    def test_parse_csv_dd_mm_yyyy_format(self):
        """DD/MM/YYYY date format should be correctly parsed."""
        csv_content = "data,descricao,valor\n25/12/2025,NATAL,-500.00\n"
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 1
        assert transactions[0].date == date(2025, 12, 25)

    def test_parse_csv_semicolon_delimiter(self):
        """CSV using semicolons as delimiter should be parsed correctly."""
        csv_content = (
            "date;description;amount\n"
            "15/01/2026;Grocery Store;-120.50\n"
            "20/01/2026;Salary Payment;5000.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2
        assert transactions[0].description == "Grocery Store"
        assert transactions[0].amount == Decimal("120.50")
        assert transactions[0].type == "debit"
        assert transactions[1].description == "Salary Payment"
        assert transactions[1].amount == Decimal("5000.00")
        assert transactions[1].type == "credit"

    def test_parse_csv_tab_delimiter(self):
        """CSV using tabs as delimiter should be parsed correctly."""
        csv_content = (
            "date\tdescription\tamount\n"
            "2026-01-15\tGrocery Store\t-120.50\n"
            "2026-01-20\tSalary Payment\t5000.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2
        assert transactions[0].description == "Grocery Store"
        assert transactions[0].amount == Decimal("120.50")
        assert transactions[0].type == "debit"
        assert transactions[1].description == "Salary Payment"
        assert transactions[1].amount == Decimal("5000.00")
        assert transactions[1].type == "credit"

    def test_parse_csv_empty_file(self):
        """A CSV with only headers and no data rows should return empty list."""
        csv_content = "date,description,amount\n"
        transactions, _ = parse_csv(csv_content.encode("utf-8"))
        assert len(transactions) == 0

    def test_parse_csv_explicit_date_format(self):
        """CSV with explicit date format should use only that format."""
        csv_content = (
            "date,description,amount\n"
            "03/04/2026,PAYMENT,-100.00\n"
        )
        # With MM/DD/YYYY format, 03/04 = March 4
        transactions, _ = parse_csv(csv_content.encode("utf-8"), date_format="MM/DD/YYYY")
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 3, 4)

        # With DD/MM/YYYY format, 03/04 = April 3
        transactions, _ = parse_csv(csv_content.encode("utf-8"), date_format="DD/MM/YYYY")
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 4, 3)

    def test_parse_csv_short_year_and_unpadded_date_formats(self):
        """CSV supports 2-digit years and single-digit month/day formats."""
        for fmt, raw_date, expected in [
            ("DD/MM/YY", "03/04/26", date(2026, 4, 3)),
            ("MM/DD/YY", "03/04/26", date(2026, 3, 4)),
            ("M/DD/YYYY", "3/04/2026", date(2026, 3, 4)),
            ("M/D/YYYY", "3/4/2026", date(2026, 3, 4)),
            ("M/DD/YY", "3/04/26", date(2026, 3, 4)),
            ("M/D/YY", "3/4/26", date(2026, 3, 4)),
        ]:
            csv_content = f"date,description,amount\n{raw_date},PAYMENT,-100.00\n"
            transactions, failed = parse_csv(csv_content.encode("utf-8"), date_format=fmt)
            assert failed == []
            assert len(transactions) == 1
            assert transactions[0].date == expected

    def test_parse_csv_auto_date_order_two_digit_year(self):
        """Auto mode also parses 2-digit-year slash dates with whole-file order."""
        csv_content = (
            "date,description,amount\n"
            "3/4/26,Coffee,-4.50\n"
            "3/14/26,Paycheck,2500.00\n"
        )
        transactions, failed = parse_csv(csv_content.encode("utf-8"))
        assert failed == []
        assert [t.date for t in transactions] == [date(2026, 3, 4), date(2026, 3, 14)]

    def test_parse_csv_us_month_name_date_formats(self):
        """CSV supports US month-name date formats both explicitly and in auto mode."""
        for fmt, raw_date, expected in [
            ("MMM DD, YYYY", "Dec 05, 2026", date(2026, 12, 5)),
            ("MMM D, YYYY", "Jan 5, 2026", date(2026, 1, 5)),
            ("MMM DD, YYYY", "Sept. 9, 2026", date(2026, 9, 9)),
            ("MMM DD, YYYY", "Jan  5, 2026 09:15:00", date(2026, 1, 5)),
            ("MMMM DD, YYYY", "December 05, 2026", date(2026, 12, 5)),
            ("MMM DD, YY", "Dec 05, 26", date(2026, 12, 5)),
            (None, "Dec 05, 2026", date(2026, 12, 5)),
            (None, "Jan 5, 2026", date(2026, 1, 5)),
            (None, "December 5, 2026", date(2026, 12, 5)),
        ]:
            csv_content = f'date,description,amount\n"{raw_date}",COFFEE,-4.50\n'
            transactions, failed = parse_csv(csv_content.encode("utf-8"), date_format=fmt)
            assert failed == [], f"failed for fmt={fmt!r}, raw_date={raw_date!r}: {failed}"
            assert len(transactions) == 1
            assert transactions[0].date == expected


def _build_test_xlsx(
    sheet_xml: str,
    shared_strings: list[str] | None = None,
    styles_xml: str | None = None,
    workbook_xml: str | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            workbook_xml
            or '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        if shared_strings is not None:
            si_xml = "".join(f"<si><t>{s}</t></si>" for s in shared_strings)
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{si_xml}</sst>',
            )
        if styles_xml is not None:
            zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


class TestParseXLSX:
    def test_parse_xlsx_shared_strings_and_serial_dates(self):
        """Parses shared strings, numeric amounts, and Excel serial dates."""
        # 46037 in 1900 date system (1899-12-30 + 46037 days) = 2026-01-15
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs>'
            "</styleSheet>"
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1">'
            '<c r="A1" t="s"><v>0</v></c>'
            '<c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="s"><v>2</v></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" s="1"><v>46037</v></c>'
            '<c r="B2" t="s"><v>3</v></c>'
            '<c r="C2"><v>-42.50</v></c>'
            "</row>"
            '<row r="3">'
            '<c r="A3" t="inlineStr"><is><t>2026-01-20</t></is></c>'
            '<c r="B3" t="inlineStr"><is><t>Salary</t></is></c>'
            '<c r="C3"><v>5000.00</v></c>'
            "</row>"
            "</sheetData>"
            "</worksheet>"
        )
        xlsx_bytes = _build_test_xlsx(
            sheet_xml=sheet_xml,
            shared_strings=["Date", "Description", "Amount", "Coffee Shop"],
            styles_xml=styles_xml,
        )

        assert detect_xlsx_columns(xlsx_bytes) == ["Date", "Description", "Amount"]
        transactions, failed = parse_xlsx(xlsx_bytes)
        assert failed == []
        assert len(transactions) == 2
        assert transactions[0].date == date(2026, 1, 15)
        assert transactions[0].description == "Coffee Shop"
        assert transactions[0].amount == Decimal("42.50")
        assert transactions[0].type == "debit"
        assert transactions[1].date == date(2026, 1, 20)
        assert transactions[1].description == "Salary"
        assert transactions[1].amount == Decimal("5000.00")
        assert transactions[1].type == "credit"

    @pytest.mark.parametrize(
        "num_fmt",
        [
            '<xf numFmtId="164"/>',  # custom hh:mm
            '<xf numFmtId="165"/>',  # custom [h]:mm:ss
            '<xf numFmtId="166"/>',  # custom [h]:mm
            '<xf numFmtId="167"/>',  # custom [hh]:mm
            '<xf numFmtId="20"/>',  # built-in h:mm
            '<xf numFmtId="45"/>',  # built-in mm:ss
        ],
    )
    def test_parse_xlsx_time_only_cell_in_date_column_is_invalid_date(self, num_fmt):
        """A cell holding only a time is not a date: it would read as 1899-12-30."""
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="4">'
            '<numFmt numFmtId="164" formatCode="hh:mm"/>'
            '<numFmt numFmtId="165" formatCode="[h]:mm:ss"/>'
            '<numFmt numFmtId="166" formatCode="[h]:mm"/>'
            '<numFmt numFmtId="167" formatCode="[hh]:mm"/>'
            "</numFmts>"
            f'<cellXfs count="3"><xf numFmtId="0"/><xf numFmtId="14"/>{num_fmt}</cellXfs>'
            "</styleSheet>"
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>Date</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>Description</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>Amount</t></is></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" s="1"><v>46037</v></c>'
            '<c r="B2" t="inlineStr"><is><t>Coffee</t></is></c>'
            '<c r="C2"><v>-4.50</v></c>'
            "</row>"
            '<row r="3">'
            '<c r="A3" s="2"><v>0.5</v></c>'
            '<c r="B3" t="inlineStr"><is><t>Lunch</t></is></c>'
            '<c r="C3"><v>-20.00</v></c>'
            "</row>"
            "</sheetData>"
            "</worksheet>"
        )
        xlsx_bytes = _build_test_xlsx(sheet_xml=sheet_xml, styles_xml=styles_xml)
        transactions, failed = parse_xlsx(xlsx_bytes)
        assert [t.date for t in transactions] == [date(2026, 1, 15)]
        assert [r.error_reason for r in failed] == ["invalid_date"]
        # The failed row shows the time the cell holds, not its serial.
        assert [r.raw_value for r in failed] == ["12:00"]

    @pytest.mark.parametrize(
        ("serial", "shown"),
        [
            ("0.4375", "10:30"),
            ("0.43784722222222", "10:30:30"),
            ("0", "00:00"),
            ("1.25", "30:00"),  # elapsed time past a day
            ("-0.5", "-0.5"),
            ("abc", "abc"),
            ("1e999999", "1e999999"),  # too large to be a time
        ],
    )
    def test_xlsx_time_text(self, serial, shown):
        from app.services.import_service import _xlsx_time_text

        assert _xlsx_time_text(serial) == shown

    @pytest.mark.parametrize(
        "code, kind",
        [
            ("hh:mm", "time"),
            ("mm:ss", "time"),
            ("[h]:mm:ss", "time"),
            ("[h]:mm", "time"),  # elapsed hours: ":mm" is minutes, not a month
            ("[hh]:mm", "time"),
            ("[H]:mm", "time"),
            ("[mm]:ss", "time"),
            ("[m]", "time"),
            ("[ss]", "time"),
            ("[$-409]dd/mm/yyyy", "date"),  # a locale bracket is not elapsed time
            ("h:mm AM/PM", "time"),
            ("h:mm:ss.000", "time"),
            ("mmm hh:mm", "date"),  # the first "m" is a month
            ("dd/mm/yyyy hh:mm", "date"),
            ("mm/yy", "date"),
            ("0.00", None),
        ],
    )
    def test_xlsx_format_kind(self, code, kind):
        from app.services.import_service import _xlsx_format_kind

        assert _xlsx_format_kind(code) == kind

    @pytest.mark.parametrize("code", ["m" * 32_000, "m" * 256, "h" + "m" * 300 + "s"])
    def test_xlsx_format_kind_skips_a_code_longer_than_excel_allows(self, code):
        import time

        from app.services.import_service import _xlsx_format_kind

        start = time.perf_counter()
        assert _xlsx_format_kind(code) is None
        assert time.perf_counter() - start < 0.05

    def test_xlsx_format_kind_reads_a_code_at_excel_length(self):
        from app.services.import_service import _xlsx_format_kind

        assert _xlsx_format_kind("hh:mm" + " " * 250) == "time"

    @pytest.mark.parametrize(
        "format_code",
        [
            "&quot;Month: &quot;mmmm",  # quoted text holding an h
            "&quot;Mês &quot;mmm",  # quoted text holding an s
            "[$-he-IL]mmmm",  # locale tag holding an h
            "[$-pt-BR]&quot;Data: &quot;dd/mm/yyyy",
        ],
    )
    def test_parse_xlsx_date_format_with_quoted_text_or_locale_tag_reads_as_date(self, format_code):
        """An h or s inside quoted text or a locale tag does not make a date format a time."""
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<numFmts count="1"><numFmt numFmtId="164" formatCode="{format_code}"/></numFmts>'
            '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="164"/></cellXfs>'
            "</styleSheet>"
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>Date</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>Description</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>Amount</t></is></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" s="1"><v>46037</v></c>'
            '<c r="B2" t="inlineStr"><is><t>Coffee</t></is></c>'
            '<c r="C2"><v>-4.50</v></c>'
            "</row>"
            "</sheetData>"
            "</worksheet>"
        )
        xlsx_bytes = _build_test_xlsx(sheet_xml=sheet_xml, styles_xml=styles_xml)
        transactions, failed = parse_xlsx(xlsx_bytes)
        assert failed == []
        assert [t.date for t in transactions] == [date(2026, 1, 15)]

    def test_parse_xlsx_invalid_zip_raises_value_error(self):
        with pytest.raises(ValueError, match="Invalid XLSX"):
            parse_xlsx(b"not a zip")

    def test_parse_xlsx_ole2_xls_raises_clear_error(self):
        with pytest.raises(ValueError, match="Legacy .xls"):
            parse_xlsx(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32)

    def test_parse_xlsx_banner_rows_leading_empty_cols_and_currency_format(self):
        """Skips title/metadata rows, leading empty cols, and does not treat USD currency format as a date."""
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="2">'
            '<numFmt numFmtId="164" formatCode="dd/mm/yyyy"/>'
            '<numFmt numFmtId="165" formatCode="#,##0.00 USD"/>'
            "</numFmts>"
            '<cellXfs count="3">'
            '<xf numFmtId="0"/>'
            '<xf numFmtId="164"/>'
            '<xf numFmtId="165"/>'
            "</cellXfs>"
            "</styleSheet>"
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1"><c r="B1" t="inlineStr"><is><t>Account Statement</t></is></c></row>'
            '<row r="2"><c r="B2" t="inlineStr"><is><t>Account: 1234</t></is></c></row>'
            '<row r="4">'
            '<c r="B4" t="inlineStr"><is><t>Transaction\nDate</t></is></c>'
            '<c r="C4" t="inlineStr"><is><t>Description</t></is></c>'
            '<c r="D4" t="inlineStr"><is><t>Amount</t></is></c>'
            "</row>"
            '<row r="5">'
            '<c r="B5" s="1"><v>46037</v></c>'
            '<c r="C5" t="inlineStr"><is><t>POS; Store; 123</t></is></c>'
            '<c r="D5" s="2"><v>-42.50</v></c>'
            "</row>"
            "</sheetData>"
            "</worksheet>"
        )
        xlsx_bytes = _build_test_xlsx(sheet_xml=sheet_xml, styles_xml=styles_xml)
        assert detect_xlsx_columns(xlsx_bytes) == ["Transaction Date", "Description", "Amount"]
        transactions, failed = parse_xlsx(xlsx_bytes)
        assert failed == []
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 1, 15)
        assert transactions[0].description == "POS; Store; 123"
        assert transactions[0].amount == Decimal("42.50")
        assert transactions[0].type == "debit"

    def test_parse_xlsx_falls_back_to_first_non_empty_sheet_with_leading_slash_target(self):
        """Uses the second sheet when the first is empty, even with /xl/... Target paths."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                "<sheets>"
                '<sheet name="Cover" sheetId="1" r:id="rId1"/>'
                '<sheet name="Transactions" sheetId="2" r:id="rId2"/>'
                "</sheets>"
                "</workbook>",
            )
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="/xl/worksheets/sheet1.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="./worksheets/sheet2.xml"/>'
                "</Relationships>",
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>',
            )
            zf.writestr(
                "xl/worksheets/sheet2.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<sheetData>"
                '<row r="1">'
                '<c r="A1" t="inlineStr"><is><t>Date</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>Description</t></is></c>'
                '<c r="C1" t="inlineStr"><is><t>Amount</t></is></c>'
                "</row>"
                '<row r="2">'
                '<c r="A2" t="d"><v>2026-02-01</v></c>'
                '<c r="B2" t="inlineStr"><is><t>Rent</t></is></c>'
                '<c r="C2"><v>-1200</v></c>'
                "</row>"
                "</sheetData>"
                "</worksheet>",
            )
        transactions, failed = parse_xlsx(buf.getvalue())
        assert failed == []
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 2, 1)
        assert transactions[0].description == "Rent"
        assert transactions[0].amount == Decimal("1200")

    def test_parse_import_file_extracts_xlsx_once_and_routes_xls(self):
        """parse_import_file parses XLSX rows once (even on soft failure) and rejects .xls clearly."""
        from unittest.mock import patch

        from app.services import import_service

        def _make_xlsx(headers: list[str], row: list[str]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                cells_h = "".join(
                    f'<c r="{chr(65 + i)}1" t="inlineStr"><is><t>{h}</t></is></c>'
                    for i, h in enumerate(headers)
                )
                cells_r = "".join(
                    f'<c r="{chr(65 + i)}2" t="inlineStr"><is><t>{v}</t></is></c>'
                    for i, v in enumerate(row)
                )
                zf.writestr(
                    "xl/worksheets/sheet1.xml",
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    f'<sheetData><row r="1">{cells_h}</row><row r="2">{cells_r}</row></sheetData>'
                    "</worksheet>",
                )
            return buf.getvalue()

        good_xlsx = _make_xlsx(["Date", "Description", "Amount"], ["2026-02-01", "Rent", "-1200"])
        with patch.object(
            import_service, "_xlsx_extract_rows", wraps=import_service._xlsx_extract_rows
        ) as spy:
            parsed = import_service.parse_import_file(good_xlsx, "statement.xlsx")
            assert spy.call_count == 1
        assert parsed.detected_format == "xlsx"
        assert parsed.parse_error is None
        assert parsed.csv_columns == ["Date", "Description", "Amount"]
        assert len(parsed.transactions) == 1

        unmapped_xlsx = _make_xlsx(["When", "What", "How Much"], ["2026-02-01", "Rent", "-1200"])
        with patch.object(
            import_service, "_xlsx_extract_rows", wraps=import_service._xlsx_extract_rows
        ) as spy:
            parsed_soft = import_service.parse_import_file(unmapped_xlsx, "custom.xlsx")
            assert spy.call_count == 1
        assert parsed_soft.detected_format == "xlsx"
        assert parsed_soft.transactions == []
        assert parsed_soft.csv_columns == ["When", "What", "How Much"]
        assert parsed_soft.parse_error is not None

        with pytest.raises(ValueError, match="Legacy \\.xls"):
            import_service.parse_import_file(
                b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64,
                "legacy.xls",
            )

    def test_parse_csv_date_with_trailing_non_time_text_falls_back_to_first_token(self):
        """Dates with trailing weekday or timezone labels still parse via first-token fallback."""
        csv_content = (
            "date,description,amount\n"
            "2024-01-16 Tue,Weekday suffix,-10.00\n"
            "2024-01-16 09:12:40 CET,Timezone suffix,-20.00\n"
            "2024-01-17 09:15:00 UTC,UTC suffix,-30.00\n"
            '"Dec 05, 2026",Month name,-40.00\n'
        )
        transactions, failed = parse_csv(csv_content.encode("utf-8"))
        assert failed == []
        assert [t.date for t in transactions] == [
            date(2024, 1, 16),
            date(2024, 1, 16),
            date(2024, 1, 17),
            date(2026, 12, 5),
        ]

    def test_parse_xlsx_and_csv_excel_error_cell_reported_as_invalid_amount(self):
        """Excel error cells like #DIV/0! are reported as invalid_amount, never 0.00 debit."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<sheetData>"
                '<row r="1">'
                '<c r="A1" t="inlineStr"><is><t>Date</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>Description</t></is></c>'
                '<c r="C1" t="inlineStr"><is><t>Amount</t></is></c>'
                "</row>"
                '<row r="2">'
                '<c r="A2" t="inlineStr"><is><t>2026-02-01</t></is></c>'
                '<c r="B2" t="inlineStr"><is><t>Div zero</t></is></c>'
                '<c r="C2" t="e"><v>#DIV/0!</v></c>'
                "</row>"
                '<row r="3">'
                '<c r="A3" t="inlineStr"><is><t>2026-02-02</t></is></c>'
                '<c r="B3" t="inlineStr"><is><t>Bad formula</t></is></c>'
                '<c r="C3" t="e"><v>#VALUE!</v></c>'
                "</row>"
                '<row r="4">'
                '<c r="A4" t="inlineStr"><is><t>2026-02-03</t></is></c>'
                '<c r="B4" t="inlineStr"><is><t>Coffee</t></is></c>'
                '<c r="C4"><v>-12.50</v></c>'
                "</row>"
                "</sheetData></worksheet>",
            )
        transactions, failed = parse_xlsx(buf.getvalue())
        assert len(transactions) == 1
        assert transactions[0].description == "Coffee"
        assert transactions[0].amount == Decimal("12.50")
        assert [(f.description, f.raw_value, f.error_reason) for f in failed] == [
            ("Div zero", "#DIV/0!", "invalid_amount"),
            ("Bad formula", "#VALUE!", "invalid_amount"),
        ]

        # Same guard applies when an Excel sheet with #DIV/0! was exported to CSV.
        csv_txns, csv_failed = parse_csv(
            b"date,description,amount\n2026-02-01,Div zero,#DIV/0!\n"
        )
        assert csv_txns == []
        assert len(csv_failed) == 1
        assert csv_failed[0].error_reason == "invalid_amount"
        assert csv_failed[0].raw_value == "#DIV/0!"

    def test_parse_csv_auto_date_order_from_whole_file(self):
        """Auto mode reads every row month-first when one date can only be MM/DD."""
        csv_content = (
            "date,description,amount\n"
            "11/03/2026,Coffee,-4.50\n"
            "11/14/2026,Paycheck,2500.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))
        assert [t.date for t in transactions] == [date(2026, 11, 3), date(2026, 11, 14)]

    def test_parse_csv_flip_amount(self):
        """Flip amount should negate amounts, swapping credit/debit."""
        csv_content = (
            "date,description,amount\n"
            "2026-01-10,EXPENSE,100.00\n"
            "2026-01-11,INCOME,-500.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"), flip_amount=True)
        assert len(transactions) == 2
        # 100.00 flipped to -100.00 => debit
        assert transactions[0].type == "debit"
        assert transactions[0].amount == Decimal("100.00")
        # -500.00 flipped to 500.00 => credit
        assert transactions[1].type == "credit"
        assert transactions[1].amount == Decimal("500.00")

    def test_parse_csv_split_columns(self):
        """CSV with inflow/outflow split columns."""
        csv_content = (
            "date,description,inflow,outflow\n"
            "2026-01-10,SALARY,5000.00,\n"
            "2026-01-11,RENT,,1200.00\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            inflow_column="inflow",
            outflow_column="outflow",
        )
        assert len(transactions) == 2
        assert transactions[0].type == "credit"
        assert transactions[0].amount == Decimal("5000.00")
        assert transactions[1].type == "debit"
        assert transactions[1].amount == Decimal("1200.00")

    def test_parse_csv_brazilian_amount(self):
        """CSV using comma as the decimal separator in the amount field."""
        csv_content = (
            "date,description,amount\n"
            '2026-01-10,SALARY,"5,000.00"\n' 
            "2026-01-11,RENT,1200.00\n"
        )

        transactions, _ = parse_csv(csv_content.encode("utf-8"))
        assert len(transactions) == 2
        assert transactions[0].amount == Decimal("5000.00")
        assert transactions[1].amount == Decimal("1200.00")

    def test_parse_csv_autodetects_payee_and_notes(self):
        """CSV with common headers for payee and notes should auto-detect them. external_id is strictly explicit."""
        csv_content = (
            "date,description,amount,merchant,transaction_id,notes\n"
            "2026-05-01,AMAZON,-25.00,Amazon.com,txn_123,Gift for John\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].payee_raw == "Amazon.com"
        assert transactions[0].external_id is None
        assert transactions[0].notes == "Gift for John"

class TestParseCsvColumnMapping:
    """Tests for customizable CSV column mapping (issue #201)."""

    def test_column_mapping_unrecognized_headers(self):
        """A CSV with headers Securo can't auto-detect parses with an explicit mapping."""
        csv_content = (
            "Posted On,Memo Line,Movement\n"
            "2026-01-10,COFFEE SHOP,-12.50\n"
            "2026-01-11,PAYCHECK,3000.00\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={
                "date": "Posted On",
                "description": "Memo Line",
                "amount": "Movement",
            },
        )
        assert len(transactions) == 2
        assert transactions[0].description == "COFFEE SHOP"
        assert transactions[0].amount == Decimal("12.50")
        assert transactions[0].type == "debit"
        assert transactions[1].description == "PAYCHECK"
        assert transactions[1].type == "credit"

    def test_column_mapping_without_mapping_raises(self):
        """The same unrecognized CSV fails without a mapping — proving the mapping is what fixes it."""
        csv_content = "Posted On,Memo Line,Movement\n2026-01-10,COFFEE SHOP,-12.50\n"
        with pytest.raises(ValueError):
            parse_csv(csv_content.encode("utf-8"))

    def test_column_mapping_overrides_autodetection(self):
        """An explicit mapping wins over a column that would otherwise auto-detect."""
        # Both `description` and `details` exist; mapping forces `details`.
        csv_content = (
            "date,description,details,amount\n"
            "2026-01-10,WRONG,RIGHT,-10.00\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={"description": "details"},
        )
        assert len(transactions) == 1
        assert transactions[0].description == "RIGHT"

    def test_column_mapping_partial_falls_back_to_autodetect(self):
        """Unmapped fields still auto-detect; only mapped fields are overridden."""
        csv_content = (
            "txn_date,description,amount\n"
            "2026-01-10,GROCERIES,-55.00\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={"date": "txn_date"},
        )
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 1, 10)
        assert transactions[0].description == "GROCERIES"
        assert transactions[0].amount == Decimal("55.00")

    def test_column_mapping_missing_column_raises(self):
        """Mapping a field to a column that doesn't exist raises a helpful error."""
        csv_content = "date,description,amount\n2026-01-10,X,-1.00\n"
        with pytest.raises(ValueError, match="nonexistent"):
            parse_csv(
                csv_content.encode("utf-8"),
                column_mapping={"amount": "nonexistent"},
            )

    def test_column_mapping_case_insensitive(self):
        """Mapping values are matched case-insensitively against CSV headers."""
        csv_content = "Date,Description,Amount\n2026-01-10,X,-1.00\n"
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={"date": "DATE", "description": "Description", "amount": "amount"},
        )
        assert len(transactions) == 1
        assert transactions[0].amount == Decimal("1.00")

    def test_column_mapping_split_inflow_outflow(self):
        """Inflow/outflow split columns can be supplied via column_mapping."""
        csv_content = (
            "Posted On,Memo,Credits,Debits\n"
            "2026-01-10,SALARY,5000.00,\n"
            "2026-01-11,RENT,,1200.00\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={
                "date": "Posted On",
                "description": "Memo",
                "inflow": "Credits",
                "outflow": "Debits",
            },
        )
        assert len(transactions) == 2
        assert transactions[0].type == "credit"
        assert transactions[0].amount == Decimal("5000.00")
        assert transactions[1].type == "debit"
        assert transactions[1].amount == Decimal("1200.00")

    def test_column_mapping_currency_and_fx_rate(self):
        """Currency and fx_rate columns can be mapped from non-standard headers."""
        csv_content = (
            "date,description,amount,ccy,exch\n"
            "2026-01-10,HOTEL,-100.00,EUR,1.08\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={"currency": "ccy", "fx_rate": "exch"},
        )
        assert len(transactions) == 1
        assert transactions[0].currency == "EUR"
        assert transactions[0].fx_rate == Decimal("1.08")

    def test_column_mapping_ignores_empty_values(self):
        """Empty mapping values are ignored and fall back to auto-detection."""
        csv_content = "date,description,amount\n2026-01-10,X,-1.00\n"
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={"date": "", "description": "  "},
        )
        assert len(transactions) == 1
        assert transactions[0].description == "X"

    def test_column_mapping_type_column_drives_credit_debit(self):
        """A mapped type column overrides the amount sign for credit/debit."""
        # All amounts are positive — only the Direction column distinguishes them.
        csv_content = (
            "Booking Date,Counterparty,Net,Direction\n"
            "2026-04-01,Whole Foods,55.00,debit\n"
            "2026-04-02,Employer Inc,4200.00,credit\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={
                "date": "Booking Date",
                "description": "Counterparty",
                "amount": "Net",
                "type": "Direction",
            },
        )
        assert len(transactions) == 2
        assert transactions[0].type == "debit"
        assert transactions[0].amount == Decimal("55.00")
        assert transactions[1].type == "credit"
        assert transactions[1].amount == Decimal("4200.00")

    def test_column_mapping_with_explicit_date_format(self):
        """Column mapping composes with an explicit date_format."""
        csv_content = (
            "Posting Date,Details,Amount\n"
            "22/03/2026,Gym Membership,-60.00\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            date_format="DD/MM/YYYY",
            column_mapping={
                "date": "Posting Date",
                "description": "Details",
                "amount": "Amount",
            },
        )
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 3, 22)
        assert transactions[0].description == "Gym Membership"

    def test_column_mapping_semicolon_delimiter(self):
        """Column mapping works on semicolon-delimited CSVs with comma decimals."""
        csv_content = (
            "Fecha;Concepto;Importe\n"
            "2026-07-02;Nomina;3.500,00\n"
            "2026-07-03;Hotel;-200,00\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={
                "date": "Fecha",
                "description": "Concepto",
                "amount": "Importe",
            },
        )
        assert len(transactions) == 2
        assert transactions[0].amount == Decimal("3500.00")
        assert transactions[0].type == "credit"
        assert transactions[1].amount == Decimal("200.00")
        assert transactions[1].type == "debit"

    def test_column_mapping_payee_external_id_notes(self):
        """Explicitly mapping payee, external_id, and notes should extract them correctly."""
        csv_content = (
            "Txn Date,Memo,Value,Counterparty,ExtRef,Comment\n"
            "2026-08-01,Purchase,-15.00,Target,ref999,Groceries\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"),
            column_mapping={
                "date": "Txn Date",
                "description": "Memo",
                "amount": "Value",
                "payee": "Counterparty",
                "external_id": "ExtRef",
                "notes": "Comment",
            },
        )
        assert len(transactions) == 1
        assert transactions[0].payee_raw == "Target"
        assert transactions[0].external_id == "ref999"
        assert transactions[0].notes == "Groceries"


class TestDetectCsvColumns:
    """Tests for detect_csv_columns — used to drive the import-UI mapping dropdowns."""

    def test_detect_basic(self):
        csv_content = b"Posted On,Memo Line,Movement\n2026-01-10,COFFEE,-12.50\n"
        assert detect_csv_columns(csv_content) == ["Posted On", "Memo Line", "Movement"]

    def test_detect_semicolon_delimiter(self):
        csv_content = b"date;description;amount\n2026-01-10;COFFEE;-12.50\n"
        assert detect_csv_columns(csv_content) == ["date", "description", "amount"]

    def test_detect_strips_whitespace_and_bom(self):
        csv_content = " date , description , amount \n2026-01-10,X,-1.00\n".encode("utf-8-sig")
        assert detect_csv_columns(csv_content) == ["date", "description", "amount"]

    def test_detect_latin1(self):
        csv_content = "Data;Histórico;Valor\n10/02/2026;PADARIA SÃO JOÃO;-25,50\n".encode("cp1252")
        assert detect_csv_columns(csv_content) == ["Data", "Histórico", "Valor"]

    def test_detect_empty_file(self):
        assert detect_csv_columns(b"") == []


class TestParseQif:
    """Tests for the parse_qif function."""

    def test_parse_qif_basic(self):
        """Parse a basic QIF file with multiple transactions."""
        qif_content = (
            "!Type:Bank\n"
            "D01/15/2026\n"
            "T-250.00\n"
            "PElectric Company\n"
            "MMonthly bill\n"
            "^\n"
            "D01/20/2026\n"
            "T1500.00\n"
            "PEmployer Inc\n"
            "MSalary\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))

        assert len(transactions) == 2

        assert transactions[0].description == "Electric Company"
        assert transactions[0].amount == Decimal("250.00")
        assert transactions[0].date == date(2026, 1, 15)
        assert transactions[0].type == "debit"

        assert transactions[1].description == "Employer Inc"
        assert transactions[1].amount == Decimal("1500.00")
        assert transactions[1].date == date(2026, 1, 20)
        assert transactions[1].type == "credit"

    def test_parse_qif_explicit_day_first_format(self):
        """An explicit DD/MM/YYYY choice must win over the US-first default."""
        qif_content = (
            "D07/03/2026\n"
            "T-100.00\n"
            "PLandlord\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"), date_format="DD/MM/YYYY")
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 3, 7)

    def test_parse_qif_explicit_month_first_format(self):
        qif_content = (
            "D07/03/2026\n"
            "T-100.00\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"), date_format="MM/DD/YYYY")
        assert transactions[0].date == date(2026, 7, 3)

    def test_parse_qif_infers_day_first_from_whole_file(self):
        """One unambiguous date (day > 12) pins the whole file to DD/MM, so
        ambiguous dates in the same file stop being parsed as MM/DD."""
        qif_content = (
            "D25/03/2026\n"
            "T-10.00\n"
            "^\n"
            "D07/03/2026\n"
            "T-20.00\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert transactions[0].date == date(2026, 3, 25)
        assert transactions[1].date == date(2026, 3, 7)

    def test_parse_qif_ambiguous_file_keeps_us_default(self):
        """A fully ambiguous file keeps the historical MM/DD-first order."""
        qif_content = (
            "D07/03/2026\n"
            "T-20.00\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert transactions[0].date == date(2026, 7, 3)

    def test_parse_qif_explicit_format_two_digit_year(self):
        qif_content = (
            "D07/03/26\n"
            "T-100.00\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"), date_format="DD/MM/YYYY")
        assert transactions[0].date == date(2026, 3, 7)

    def test_parse_qif_memo_as_description(self):
        """When no payee, memo should be used as description."""
        qif_content = (
            "D02/10/2026\n"
            "T-50.00\n"
            "MGrocery purchase\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].description == "Grocery purchase"

    def test_parse_qif_unknown_description(self):
        """When no payee or memo, description should be 'Unknown'."""
        qif_content = (
            "D03/01/2026\n"
            "T-10.00\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].description == "Unknown"

    def test_parse_qif_iso_date(self):
        """QIF with YYYY-MM-DD date format."""
        qif_content = (
            "D2026-03-15\n"
            "T-100.00\n"
            "PTest\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 3, 15)

    def test_parse_qif_skips_invalid_blocks(self):
        """Blocks without date or amount should be skipped."""
        qif_content = (
            "!Type:Bank\n"
            "^\n"
            "POrphan payee\n"
            "^\n"
            "D01/01/2026\n"
            "T-50.00\n"
            "PValid\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].description == "Valid"

    def test_parse_qif_windows_1252_encoding(self):
        """QIF with accented characters encoded in Windows-1252 (Microsoft Money)."""
        qif_text = (
            "D01/10/2026\n"
            "T-300.00\n"
            "PPagamento cartão\n"
            "MCompra em São Paulo\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_text.encode("cp1252"))

        assert len(transactions) == 1
        assert transactions[0].description == "Pagamento cartão"
        assert transactions[0].amount == Decimal("300.00")
        assert transactions[0].type == "debit"

    def test_parse_qif_comma_in_amount(self):
        """QIF amounts with comma thousands separator."""
        qif_content = (
            "D01/01/2026\n"
            "T-1,250.00\n"
            "PBig Purchase\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].amount == Decimal("1250.00")

    def test_parse_qif_comma_grouped_and_comma_decimal_in_the_same_file(self):
        """QIF has no column types: each amount's own shape decides the comma.

        "1,250" and "1,250,000" keep importing as the grouped amounts they
        were before, while "25,50" is a decimal — in one file.
        """
        qif_content = (
            "D01/01/2026\n"
            "T-1,250\n"
            "PGrouped\n"
            "^\n"
            "D01/02/2026\n"
            "T-1,250,000\n"
            "PGrouped twice\n"
            "^\n"
            "D01/03/2026\n"
            "T25,50\n"
            "PDecimal\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert failed_rows == []
        assert [(t.description, t.amount, t.type) for t in transactions] == [
            ("Grouped", Decimal("1250"), "debit"),
            ("Grouped twice", Decimal("1250000"), "debit"),
            ("Decimal", Decimal("25.50"), "credit"),
        ]

    def test_parse_qif_latin1_encoding(self):
        """QIF files from legacy software (e.g. Microsoft Money) using Latin-1 encoding."""
        qif_content = (
            "!Type:Bank\n"
            "D01/15/2026\n"
            "T-75.00\n"
            "PCaf\u00e9 Fran\u00e7ais\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("latin-1"))
        assert len(transactions) == 1
        assert transactions[0].description == "Caf\u00e9 Fran\u00e7ais"
        assert transactions[0].amount == Decimal("75.00")
        assert transactions[0].type == "debit"

    def test_parse_qif_reads_windows_1252_minus_and_euro(self):
        """A legacy export writes the minus as 0x96 and the euro as 0x80.

        Read as Latin-1 those bytes are C1 controls: the sign is lost, so the
        debit is dropped instead of imported. cp1252 reads them as the en dash
        and the euro sign the file meant.
        """
        qif_content = b"D01/15/2026\nT\x9625,50\nPCAFE 3\x80\n^\n"
        transactions, failed_rows = parse_qif(qif_content)
        assert failed_rows == []
        assert transactions[0].description == "CAFE 3\u20ac"
        assert transactions[0].amount == Decimal("25.50")
        assert transactions[0].type == "debit"

    def test_parse_qif_two_digit_year(self):
        """QIF with 2-digit year date formats (common in Microsoft Money)."""
        qif_content = (
            "D01/15/26\n"
            "T-50.00\n"
            "PTest\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 1, 15)

    def test_parse_qif_apostrophe_two_digit_year(self):
        """QIF with apostrophe separator and 2-digit year (Microsoft Money format)."""
        qif_content = (
            "D01/15'26\n"
            "T-100.00\n"
            "PTest\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 1, 15)


    def test_parse_qif_apostrophe_space_padded_year(self):
        """Quicken writes 2000-2009 dates with a space-padded year."""
        qif_content = (
            "D3/ 1' 8\n"
            "T-100.00\n"
            "PTest\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert failed_rows == []
        assert transactions[0].date == date(2008, 3, 1)

class TestParseCamt:
    """Tests for the parse_camt function (ISO 20022 XML)."""

    def _make_camt_xml(self, entries_xml: str) -> bytes:
        """Helper to wrap entries in a valid CAMT.053 XML structure."""
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">'
            '<BkToCstmrStmt><Stmt>'
            f'{entries_xml}'
            '</Stmt></BkToCstmrStmt>'
            '</Document>'
        ).encode('utf-8')

    def test_parse_camt_basic(self):
        """Parse a basic CAMT file with credit and debit entries."""
        entries = (
            '<Ntry>'
            '<Amt Ccy="BRL">1500.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-15</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Salary Payment</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
            '<Ntry>'
            '<Amt Ccy="BRL">250.00</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-16</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Electric Bill</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._make_camt_xml(entries))

        assert len(transactions) == 2

        assert transactions[0].description == "Salary Payment"
        assert transactions[0].amount == Decimal("1500.00")
        assert transactions[0].type == "credit"
        assert transactions[0].date == date(2026, 1, 15)

        assert transactions[1].description == "Electric Bill"
        assert transactions[1].amount == Decimal("250.00")
        assert transactions[1].type == "debit"
        assert transactions[1].date == date(2026, 1, 16)

    def test_parse_camt_valdt_fallback(self):
        """When BookgDt is missing, ValDt should be used."""
        entries = (
            '<Ntry>'
            '<Amt Ccy="BRL">100.00</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<ValDt><Dt>2026-02-20</Dt></ValDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Test</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._make_camt_xml(entries))
        assert len(transactions) == 1
        assert transactions[0].date == date(2026, 2, 20)

    def test_parse_camt_description_fallbacks(self):
        """Description should fall back through various paths."""
        # Creditor name fallback
        entries = (
            '<Ntry>'
            '<Amt Ccy="BRL">50.00</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-01</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RltdPties><Cdtr><Nm>Store ABC</Nm></Cdtr></RltdPties></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._make_camt_xml(entries))
        assert len(transactions) == 1
        assert transactions[0].description == "Store ABC"

    @pytest.mark.parametrize(
        "direction, reversal, expected",
        [
            ("CRDT", "", "Sender"),
            ("DBIT", "", "Receiver"),
            ("CRDT", "<RvslInd>true</RvslInd>", "Receiver"),
            ("DBIT", "<RvslInd>true</RvslInd>", "Sender"),
        ],
    )
    @pytest.mark.parametrize(
        "name", ["<Nm>{}</Nm>", "<Pty><Nm>{}</Nm></Pty>"], ids=["v02", "v08"]
    )
    def test_parse_camt_description_names_the_counterparty(
        self, name, direction, reversal, expected
    ):
        """Without remittance text, the entry is named after the other side."""
        entries = (
            '<Ntry>'
            '<Amt Ccy="EUR">50.00</Amt>'
            f'<CdtDbtInd>{direction}</CdtDbtInd>{reversal}'
            '<BookgDt><Dt>2026-01-01</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RltdPties>'
            f'<Dbtr>{name.format("Sender")}</Dbtr>'
            f'<Cdtr>{name.format("Receiver")}</Cdtr>'
            '</RltdPties></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, _ = parse_camt(self._make_camt_xml(entries))
        assert transactions[0].description == expected

    def test_parse_camt_does_not_name_an_entry_after_the_account_holder(self):
        """Money in with only the creditor, who is the holder, given."""
        entries = (
            '<Ntry>'
            '<Amt Ccy="EUR">50.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-01</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RltdPties><Cdtr><Nm>Me</Nm></Cdtr></RltdPties></TxDtls></NtryDtls>'
            '<AddtlNtryInf>Cash deposit</AddtlNtryInf>'
            '</Ntry>'
        )
        transactions, _ = parse_camt(self._make_camt_xml(entries))
        assert transactions[0].description == "Cash deposit"

    def test_parse_camt_unknown_description(self):
        """When no description paths exist, should default to 'Unknown'."""
        entries = (
            '<Ntry>'
            '<Amt Ccy="BRL">75.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-01</Dt></BookgDt>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._make_camt_xml(entries))
        assert len(transactions) == 1
        assert transactions[0].description == "Unknown"

    def test_parse_camt_skips_entries_without_date(self):
        """Entries without any date should be skipped."""
        entries = (
            '<Ntry>'
            '<Amt Ccy="BRL">100.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '</Ntry>'
            '<Ntry>'
            '<Amt Ccy="BRL">200.00</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-03-01</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Valid</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._make_camt_xml(entries))
        assert len(transactions) == 1
        assert transactions[0].description == "Valid"

    def test_parse_camt_no_namespace(self):
        """CAMT XML without namespace should still be parsed."""
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Document>'
            '<BkToCstmrStmt><Stmt>'
            '<Ntry>'
            '<Amt Ccy="BRL">300.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-10</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>No NS</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
            '</Stmt></BkToCstmrStmt>'
            '</Document>'
        ).encode('utf-8')
        transactions, failed_rows = parse_camt(xml)
        assert len(transactions) == 1
        assert transactions[0].description == "No NS"
        assert transactions[0].amount == Decimal("300.00")

    def test_parse_camt052_bktocstmracctrpt(self):
        """CAMT.052 (intraday report) uses BkToCstmrAcctRpt/Rpt instead of
        BkToCstmrStmt/Stmt. Several European banks — including German
        Volksbanken/Raiffeisenbanken — only offer CAMT.052 exports, not .053.
        """
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.052.001.08">'
            '<BkToCstmrAcctRpt><Rpt>'
            '<Ntry>'
            '<Amt Ccy="EUR">42.50</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-07-14</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Supermarket</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
            '</Rpt></BkToCstmrAcctRpt>'
            '</Document>'
        ).encode('utf-8')
        transactions, failed_rows = parse_camt(xml)
        assert len(transactions) == 1
        assert transactions[0].description == "Supermarket"
        assert transactions[0].amount == Decimal("42.50")
        assert transactions[0].type == "debit"
        assert transactions[0].date == date(2026, 7, 14)

    def test_parse_camt052_skips_pending_entries(self):
        """CAMT.052 intraday reports can include PDNG (pending) entries for
        transactions that haven't settled yet. These must be skipped, since
        the same transaction reappears as BOOK once it settles - importing
        both would create a duplicate.
        """
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.052.001.08">'
            '<BkToCstmrAcctRpt><Rpt>'
            '<Ntry>'
            '<Amt Ccy="EUR">42.50</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<Sts>PDNG</Sts>'
            '<BookgDt><Dt>2026-07-14</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Supermarket (pending)</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
            '<Ntry>'
            '<Amt Ccy="EUR">42.50</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<Sts><Cd>BOOK</Cd></Sts>'
            '<BookgDt><Dt>2026-07-15</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Supermarket (booked)</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
            '</Rpt></BkToCstmrAcctRpt>'
            '</Document>'
        ).encode('utf-8')
        transactions, failed_rows = parse_camt(xml)
        assert len(transactions) == 1
        assert transactions[0].description == "Supermarket (booked)"

    def test_parse_camt_keeps_pretty_printed_booked_entries(self):
        """A wrapped <Sts><Cd>BOOK</Cd></Sts> in pretty-printed (indented) XML
        must still be recognized as BOOK. The <Sts> element's own text is the
        whitespace before <Cd>, so the status lookup has to prefer Sts/Cd -
        otherwise the whitespace masks the code and booked entries get skipped.
        """
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08">\n'
            '  <BkToCstmrStmt>\n'
            '    <Stmt>\n'
            '      <Ntry>\n'
            '        <Amt Ccy="EUR">42.50</Amt>\n'
            '        <CdtDbtInd>DBIT</CdtDbtInd>\n'
            '        <Sts>\n'
            '          <Cd>BOOK</Cd>\n'
            '        </Sts>\n'
            '        <BookgDt><Dt>2026-07-15</Dt></BookgDt>\n'
            '        <NtryDtls><TxDtls><RmtInf><Ustrd>Booked</Ustrd></RmtInf></TxDtls></NtryDtls>\n'
            '      </Ntry>\n'
            '    </Stmt>\n'
            '  </BkToCstmrStmt>\n'
            '</Document>\n'
        ).encode('utf-8')
        transactions, failed_rows = parse_camt(xml)
        assert len(transactions) == 1
        assert transactions[0].description == "Booked"
        assert transactions[0].amount == Decimal("42.50")


class TestParseOfx:
    """Tests for the parse_ofx function."""

    def _make_ofx(self, transactions_sgml: str) -> bytes:
        """Helper to wrap transaction SGML in a valid OFX structure."""
        return (
            "OFXHEADER:100\n"
            "DATA:OFXSGML\n"
            "VERSION:102\n"
            "SECURITY:NONE\n"
            "ENCODING:USASCII\n"
            "CHARSET:1252\n"
            "COMPRESSION:NONE\n"
            "OLDFILEUID:NONE\n"
            "NEWFILEUID:NONE\n"
            "\n"
            "<OFX>\n"
            "<SIGNONMSGSRSV1>\n"
            "<SONRS>\n"
            "<STATUS><CODE>0<SEVERITY>INFO</STATUS>\n"
            "<DTSERVER>20260101\n"
            "<LANGUAGE>POR\n"
            "</SONRS>\n"
            "</SIGNONMSGSRSV1>\n"
            "<BANKMSGSRSV1>\n"
            "<STMTTRNRS>\n"
            "<TRNUID>1001\n"
            "<STATUS><CODE>0<SEVERITY>INFO</STATUS>\n"
            "<STMTRS>\n"
            "<CURDEF>BRL\n"
            "<BANKACCTFROM>\n"
            "<BANKID>0001\n"
            "<ACCTID>12345\n"
            "<ACCTTYPE>CHECKING\n"
            "</BANKACCTFROM>\n"
            "<BANKTRANLIST>\n"
            "<DTSTART>20260101\n"
            "<DTEND>20260131\n"
            f"{transactions_sgml}\n"
            "</BANKTRANLIST>\n"
            "</STMTRS>\n"
            "</STMTTRNRS>\n"
            "</BANKMSGSRSV1>\n"
            "</OFX>\n"
        ).encode("ascii")

    def test_parse_ofx_extracts_fitid(self):
        """FITID from OFX transactions populates external_id."""
        ofx = self._make_ofx(
            "<STMTTRN>\n"
            "<TRNTYPE>DEBIT\n"
            "<DTPOSTED>20260115\n"
            "<TRNAMT>-985.50\n"
            "<FITID>TXN001ABC\n"
            "<MEMO>PIX ENVIADO - FULANO\n"
            "</STMTTRN>\n"
        )
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].external_id == "TXN001ABC"
        assert transactions[0].amount == Decimal("985.50")
        assert transactions[0].type == "debit"

    @pytest.mark.parametrize(
        "dtposted",
        [
            "<DTPOSTED>20260115000000[+1:CET]",
            "<DTPOSTED>20260115235900[-8:PST]",
            "<DTPOSTED >20260115000000[+1:CET]",
            "<DTPOSTED><![CDATA[20260115000000[+1:CET]]]></DTPOSTED>",
        ],
    )
    def test_parse_ofx_keeps_the_bank_date_with_a_timezone_offset(self, dtposted):
        """DTPOSTED with a [offset:TZ] suffix keeps the day the bank printed."""
        ofx = self._make_ofx(
            "<STMTTRN>\n"
            "<TRNTYPE>DEBIT\n"
            f"{dtposted}\n"
            "<TRNAMT>-10.00\n"
            "<FITID>TZ1\n"
            "<MEMO>CARD PAYMENT\n"
            "</STMTTRN>\n"
        )
        transactions = parse_ofx(ofx)

        assert transactions[0].date == date(2026, 1, 15)

    def test_parse_ofx_keeps_duplicate_looking_transactions(self):
        """Transactions with same fields but different FITIDs are both kept."""
        ofx = self._make_ofx(
            "<STMTTRN>\n"
            "<TRNTYPE>DEBIT\n"
            "<DTPOSTED>20260115\n"
            "<TRNAMT>-985.50\n"
            "<FITID>FITID_001\n"
            "<MEMO>PIX ENVIADO - FULANO\n"
            "</STMTTRN>\n"
            "<STMTTRN>\n"
            "<TRNTYPE>DEBIT\n"
            "<DTPOSTED>20260115\n"
            "<TRNAMT>-985.50\n"
            "<FITID>FITID_002\n"
            "<MEMO>PIX ENVIADO - FULANO\n"
            "</STMTTRN>\n"
        )
        transactions = parse_ofx(ofx)

        assert len(transactions) == 2
        assert transactions[0].external_id == "FITID_001"
        assert transactions[1].external_id == "FITID_002"
        assert transactions[0].amount == transactions[1].amount
        assert transactions[0].description == transactions[1].description

    def test_parse_ofx_skips_balance_summary_rows_with_empty_fitid(self):
        """Banco do Brasil emits Saldo Anterior/Saldo do dia as STMTTRN with empty
        FITID. These should be silently skipped instead of aborting the import."""
        ofx = self._make_ofx(
            "<STMTTRN>\n"
            "<TRNTYPE>OTHER\n"
            "<DTPOSTED>20260101\n"
            "<TRNAMT>0.00\n"
            "<FITID>\n"
            "<MEMO>Saldo Anterior\n"
            "</STMTTRN>\n"
            "<STMTTRN>\n"
            "<TRNTYPE>DEBIT\n"
            "<DTPOSTED>20260115\n"
            "<TRNAMT>-985.50\n"
            "<FITID>TXN001ABC\n"
            "<MEMO>PIX ENVIADO - FULANO\n"
            "</STMTTRN>\n"
            "<STMTTRN>\n"
            "<TRNTYPE>OTHER\n"
            "<DTPOSTED>20260131\n"
            "<TRNAMT>0.00\n"
            "<FITID>\n"
            "<MEMO>Saldo do dia\n"
            "</STMTTRN>\n"
        )
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].external_id == "TXN001ABC"
        assert transactions[0].description == "PIX ENVIADO - FULANO"

    def test_parse_ofx_keeps_real_transactions_with_empty_fitid(self):
        """A real transaction missing a FITID should still be imported (without
        an external_id), not abort the whole file."""
        ofx = self._make_ofx(
            "<STMTTRN>\n"
            "<TRNTYPE>DEBIT\n"
            "<DTPOSTED>20260115\n"
            "<TRNAMT>-100.00\n"
            "<FITID>\n"
            "<MEMO>UBER TRIP\n"
            "</STMTTRN>\n"
        )
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].external_id is None
        assert transactions[0].description == "UBER TRIP"
        assert transactions[0].amount == Decimal("100.00")

    def _make_ofx_xml(
        self, memo: str, xml_encoding: str, *, prolog: bool = True, ofx_pi: bool = True
    ) -> bytes:
        """Helper to build an OFX 2.x document: XML prolog, no SGML header
        block (e.g. Erste Bank's "MS Money Sunset Deluxe" export).

        The XML declaration is optional in XML 1.0 and the <?OFX ?> instruction
        can be dropped too, so `prolog` and `ofx_pi` cover the headerless
        variants that reach ofxparse with nothing before the first tag.
        """
        text = (
            (f'<?xml version="1.0" encoding="{xml_encoding}" ?>' if prolog else "")
            + ('<?OFX OFXHEADER="200" VERSION="202" SECURITY="NONE" '
               'OLDFILEUID="NONE" NEWFILEUID="NONE"?>' if ofx_pi else "")
            + "<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>EUR</CURDEF>"
            "<BANKACCTFROM><BANKID>1</BANKID><ACCTID>1</ACCTID>"
            "<ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>"
            "<BANKTRANLIST><DTSTART>20260101</DTSTART><DTEND>20260131</DTEND>"
            "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260115</DTPOSTED>"
            "<TRNAMT>-10.00</TRNAMT><FITID>1</FITID>"
            f"<MEMO>{memo}</MEMO></STMTTRN>"
            "</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"
        )
        return text.encode(xml_encoding.lower().replace("iso-8859-1", "latin-1"))

    def test_parse_ofx_xml_format_without_sgml_header(self):
        """OFX 2.x/XML files (no SGML header block) with UTF-8 non-ASCII
        characters should parse without raising UnicodeDecodeError."""
        ofx = self._make_ofx_xml("1 Aufladung(en) für Konto", "utf-8")
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].description == "1 Aufladung(en) für Konto"
        assert transactions[0].amount == Decimal("10.00")
        assert transactions[0].type == "debit"

    def test_parse_ofx_xml_format_latin1(self):
        """OFX 2.x/XML files declaring and using Latin-1 should decode
        correctly, proving the fix doesn't hardcode UTF-8."""
        ofx = self._make_ofx_xml("Café Paris", "ISO-8859-1")
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].description == "Café Paris"

    def test_parse_ofx_xml_format_ascii_only(self):
        """OFX 2.x/XML files with pure-ASCII content should still parse
        correctly after the SGML header injection."""
        ofx = self._make_ofx_xml("Grocery Store", "utf-8")
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].description == "Grocery Store"
        assert transactions[0].amount == Decimal("10.00")

    def test_parse_ofx_xml_format_without_xml_prolog(self):
        """The XML declaration is optional, so an OFX 2.x file may open with
        just its <?OFX ?> instruction. It reaches ofxparse with nothing before
        the first tag, so it hits the same bug and needs the same header."""
        ofx = self._make_ofx_xml("Aufladung für Konto", "utf-8", prolog=False)
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].description == "Aufladung für Konto"

    def test_parse_ofx_xml_format_bare_ofx_element(self):
        """Neither declaration is required: a document opening straight on
        <OFX> is the same headerless case."""
        ofx = self._make_ofx_xml("Café Paris", "utf-8", prolog=False, ofx_pi=False)
        transactions = parse_ofx(ofx)

        assert len(transactions) == 1
        assert transactions[0].description == "Café Paris"

    def test_parse_ofx_sgml_header_is_not_duplicated(self):
        """A real OFX 1.x file already has a header before its first tag, so it
        must be left untouched rather than given a second one."""
        ofx = self._make_ofx_xml("Grocery Store", "utf-8", prolog=False, ofx_pi=False)
        sgml = (
            b"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
            b"ENCODING:UTF-8\r\nCHARSET:NONE\r\nCOMPRESSION:NONE\r\n"
            b"OLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n" + ofx
        )
        assert _preprocess_ofx(sgml).count(b"OFXHEADER:") == 1
        assert parse_ofx(sgml)[0].description == "Grocery Store"

    def test_parse_ofx_sgml_header_iso_8859_1_encoding(self):
        """OFX 1.x files with ENCODING:ISO-8859-1 in the SGML header should
        parse without UnboundLocalError (ofxparse only handles USASCII,
        UNICODE and UTF-8)."""
        sgml = (
            b"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
            b"ENCODING:ISO-8859-1\r\nCHARSET:8859-1\r\nCOMPRESSION:NONE\r\n"
            b"OLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
            b"<OFX>\r\n"
            b"<SIGNONMSGSRSV1>\r\n<SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
            b"<DTSERVER>20260115<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>\r\n"
            b"<BANKMSGSRSV1>\r\n"
            b"<STMTTRNRS><STMTRS><CURDEF>BRL>\r\n"
            b"<BANKTRANLIST>\r\n"
            b"<STMTTRN><TRNTYPE>POS<DTPOSTED>20260115<TRNAMT>-25.50<FITID>TX001"
            b"<NAME>Caf\xe9 Express</NAME></STMTTRN>\r\n"
            b"</BANKTRANLIST>\r\n"
            b"<LEDGERBAL><BALAMT>1000.00<DTASOF>20260115</LEDGERBAL>\r\n"
            b"</STMTRS></STMTTRNRS>\r\n"
            b"</BANKMSGSRSV1>\r\n"
            b"</OFX>"
        )
        transactions = parse_ofx(sgml)
        assert len(transactions) == 1
        assert transactions[0].description == "Caf\xe9 Express"

    def test_parse_ofx_sgml_header_windows_1252_encoding(self):
        """OFX 1.x files with ENCODING:WINDOWS-1252 should parse correctly."""
        sgml = (
            b"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
            b"ENCODING:WINDOWS-1252\r\nCHARSET:1252\r\nCOMPRESSION:NONE\r\n"
            b"OLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
            b"<OFX>\r\n"
            b"<SIGNONMSGSRSV1>\r\n<SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
            b"<DTSERVER>20260115<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>\r\n"
            b"<BANKMSGSRSV1>\r\n"
            b"<STMTTRNRS><STMTRS><CURDEF>BRL>\r\n"
            b"<BANKTRANLIST>\r\n"
            b"<STMTTRN><TRNTYPE>POS<DTPOSTED>20260115<TRNAMT>-50.00<FITID>TX002"
            b"<NAME>Loj\xe3 Center</NAME></STMTTRN>\r\n"
            b"</BANKTRANLIST>\r\n"
            b"<LEDGERBAL><BALAMT>1000.00<DTASOF>20260115</LEDGERBAL>\r\n"
            b"</STMTRS></STMTTRNRS>\r\n"
            b"</BANKMSGSRSV1>\r\n"
            b"</OFX>"
        )
        transactions = parse_ofx(sgml)
        assert len(transactions) == 1
        assert transactions[0].description == "Loj\xe3 Center"

    def test_parse_ofx_windows_1252_charset_decodes_typographic_characters(self):
        """WINDOWS-1252/CP1252 must normalise to CHARSET:1252, not 8859-1.

        Byte 0x96 is an en dash (U+2013) in Windows-1252 but an undefined
        C1 control code in ISO-8859-1 — declaring the wrong CHARSET would
        have ofxparse decode this byte as the control code instead of the
        dash the source bank actually meant.
        """
        sgml = (
            b"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
            b"ENCODING:WINDOWS-1252\r\nCHARSET:1252\r\nCOMPRESSION:NONE\r\n"
            b"OLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
            b"<OFX>\r\n"
            b"<SIGNONMSGSRSV1>\r\n<SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
            b"<DTSERVER>20260115<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>\r\n"
            b"<BANKMSGSRSV1>\r\n"
            b"<STMTTRNRS><STMTRS><CURDEF>BRL>\r\n"
            b"<BANKTRANLIST>\r\n"
            b"<STMTTRN><TRNTYPE>POS<DTPOSTED>20260115<TRNAMT>-15.00<FITID>TX005"
            b"<NAME>Loja A \x96 Filial B</NAME></STMTTRN>\r\n"
            b"</BANKTRANLIST>\r\n"
            b"<LEDGERBAL><BALAMT>1000.00<DTASOF>20260115</LEDGERBAL>\r\n"
            b"</STMTRS></STMTTRNRS>\r\n"
            b"</BANKMSGSRSV1>\r\n"
            b"</OFX>"
        )
        transactions = parse_ofx(sgml)
        assert len(transactions) == 1
        assert transactions[0].description == "Loja A – Filial B"

    def test_parse_ofx_sgml_header_unknown_encoding_fallback(self):
        """An OFX file with a completely unknown ENCODING value should fall
        back to UTF-8 without crashing."""
        sgml = (
            b"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
            b"ENCODING:UNKNOWN-CODEC\r\nCHARSET:8859-1\r\nCOMPRESSION:NONE\r\n"
            b"OLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
            b"<OFX>\r\n"
            b"<SIGNONMSGSRSV1>\r\n<SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
            b"<DTSERVER>20260115<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>\r\n"
            b"<BANKMSGSRSV1>\r\n"
            b"<STMTTRNRS><STMTRS><CURDEF>BRL>\r\n"
            b"<BANKTRANLIST>\r\n"
            b"<STMTTRN><TRNTYPE>POS<DTPOSTED>20260115<TRNAMT>-10.00<FITID>TX003"
            b"<NAME>Simple Transaction</NAME></STMTTRN>\r\n"
            b"</BANKTRANLIST>\r\n"
            b"<LEDGERBAL><BALAMT>1000.00<DTASOF>20260115</LEDGERBAL>\r\n"
            b"</STMTRS></STMTTRNRS>\r\n"
            b"</BANKMSGSRSV1>\r\n"
            b"</OFX>"
        )
        transactions = parse_ofx(sgml)
        assert len(transactions) == 1
        assert transactions[0].description == "Simple Transaction"

    @pytest.mark.parametrize("declared", [b"UTF - 8", b"UTF8", b"utf-8"])
    def test_parse_ofx_sgml_header_utf8_spelled_differently(self, declared):
        """ofxparse compares the ENCODING value exactly, so a UTF-8 file that
        spells it another way must be rewritten, not left alone. C6 Bank
        (Brazil) writes ``ENCODING: UTF - 8`` with ``CHARSET: 1252``."""
        sgml = (
            b"OFXHEADER: 100\r\nDATA: OFXSGML\r\nVERSION: 102\r\nSECURITY: NONE\r\n"
            b"ENCODING: " + declared + b"\r\nCHARSET: 1252\r\nCOMPRESSION: NONE\r\n"
            b"OLDFILEUID: NONE\r\nNEWFILEUID: NONE\r\n\r\n"
            b"<OFX>\r\n"
            b"<SIGNONMSGSRSV1>\r\n<SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
            b"<DTSERVER>20260115<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>\r\n"
            b"<BANKMSGSRSV1>\r\n"
            b"<STMTTRNRS><STMTRS><CURDEF>BRL>\r\n"
            b"<BANKTRANLIST>\r\n"
            b"<STMTTRN><TRNTYPE>POS<DTPOSTED>20260115<TRNAMT>-25.50<FITID>TX004"
            b"<NAME>" + "Café Express".encode() + b"</NAME></STMTTRN>\r\n"
            b"</BANKTRANLIST>\r\n"
            b"<LEDGERBAL><BALAMT>1000.00<DTASOF>20260115</LEDGERBAL>\r\n"
            b"</STMTRS></STMTTRNRS>\r\n"
            b"</BANKMSGSRSV1>\r\n"
            b"</OFX>"
        )
        transactions = parse_ofx(sgml)
        assert len(transactions) == 1
        assert transactions[0].description == "Café Express"

    def test_parse_ofx_body_encoding_line_not_corrupted(self):
        """Transaction memo content that happens to contain 'ENCODING:' on a
        new line must not be rewritten by the header normalisation."""
        sgml = (
            b"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
            b"ENCODING:ISO-8859-1\r\nCHARSET:8859-1\r\nCOMPRESSION:NONE\r\n"
            b"OLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
            b"<OFX>\r\n"
            b"<SIGNONMSGSRSV1>\r\n<SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
            b"<DTSERVER>20260115<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>\r\n"
            b"<BANKMSGSRSV1>\r\n"
            b"<STMTTRNRS><STMTRS><CURDEF>BRL>\r\n"
            b"<BANKTRANLIST>\r\n"
            b"<STMTTRN><TRNTYPE>POS<DTPOSTED>20260115<TRNAMT>-30.00<FITID>TX004"
            b"<NAME>Rate: ENCODING:WINDOWS-1252 promo</NAME></STMTTRN>\r\n"
            b"</BANKTRANLIST>\r\n"
            b"<LEDGERBAL><BALAMT>1000.00<DTASOF>20260115</LEDGERBAL>\r\n"
            b"</STMTRS></STMTTRNRS>\r\n"
            b"</BANKMSGSRSV1>\r\n"
            b"</OFX>"
        )
        transactions = parse_ofx(sgml)
        assert len(transactions) == 1
        assert "ENCODING:WINDOWS-1252" in transactions[0].description

    def test_normalize_ofx_encoding_only_affects_preamble(self):
        """_normalize_ofx_encoding must only touch the preamble before the
        first '<', never the body."""
        from app.services.import_service import _normalize_ofx_encoding

        text = (
            "ENCODING:ISO-8859-1\r\nCHARSET:8859-1\r\n\r\n"
            "<OFX><MEMO>\r\nENCODING:WINDOWS-1252 line</MEMO>"
        )
        result = _normalize_ofx_encoding(text, "latin-1")
        # Preamble should be normalised
        assert "ENCODING:USASCII" in result.split("<")[0]
        # Body should be untouched
        assert "ENCODING:WINDOWS-1252" in result.split("<", 1)[1]


# ═══════════════════════════════════════════════════════════════════════════
# MULTI-CURRENCY PARSING TESTS
# ═══════════════════════════════════════════════════════════════════════════


class TestCsvCurrencyParsing:
    """Tests for CSV parsing with currency and fx_rate columns."""

    def test_parse_csv_with_currency_column(self):
        """CSV with a 'currency' column should populate the currency field."""
        csv_content = (
            "date,description,amount,currency\n"
            "2026-01-10,Amazon Purchase,-120.50,USD\n"
            "2026-01-11,Local Store,-45.00,BRL\n"
            "2026-01-12,Euro Payment,-80.00,EUR\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 3
        assert transactions[0].currency == "USD"
        assert transactions[1].currency == "BRL"
        assert transactions[2].currency == "EUR"

    def test_parse_csv_with_moeda_column(self):
        """CSV with Portuguese 'moeda' column should detect currency."""
        csv_content = (
            "data,descricao,valor,moeda\n"
            "10/01/2026,AMAZON,-120.50,USD\n"
            "11/01/2026,PIX RECEBIDO,500.00,BRL\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2
        assert transactions[0].currency == "USD"
        assert transactions[1].currency == "BRL"

    def test_parse_csv_with_fx_rate_column(self):
        """CSV with 'fx_rate' column should populate the fx_rate field."""
        csv_content = (
            "date,description,amount,currency,fx_rate\n"
            "2026-01-10,Amazon Purchase,-120.50,USD,5.25\n"
            "2026-01-11,Local Store,-45.00,BRL,\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2
        assert transactions[0].currency == "USD"
        assert transactions[0].fx_rate == Decimal("5.25")
        assert transactions[1].currency == "BRL"
        assert transactions[1].fx_rate is None

    def test_parse_csv_with_taxa_cambio_column(self):
        """CSV with Portuguese 'taxa_cambio' column should detect fx_rate."""
        csv_content = (
            "data,descricao,valor,moeda,taxa_cambio\n"
            '10/01/2026,COMPRA EXTERIOR,-200.00,USD,"5,30"\n'
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 1
        assert transactions[0].fx_rate == Decimal("5.30")

    def test_parse_csv_without_currency_column(self):
        """CSV without currency column should leave currency as None."""
        csv_content = (
            "date,description,amount\n"
            "2026-01-10,GROCERY,-50.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 1
        assert transactions[0].currency is None
        assert transactions[0].fx_rate is None


class TestCamtCurrencyParsing:
    """Tests for CAMT parsing with currency extraction."""

    def _make_camt_xml(self, entries_xml: str) -> bytes:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">'
            '<BkToCstmrStmt><Stmt>'
            f'{entries_xml}'
            '</Stmt></BkToCstmrStmt>'
            '</Document>'
        ).encode('utf-8')

    def test_parse_camt_extracts_currency(self):
        """CAMT parser should extract currency from Ccy attribute on Amt element."""
        entries = (
            '<Ntry>'
            '<Amt Ccy="USD">500.00</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-15</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Wire Transfer</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
            '<Ntry>'
            '<Amt Ccy="EUR">300.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-16</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Euro Payment</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._make_camt_xml(entries))

        assert len(transactions) == 2
        assert transactions[0].currency == "USD"
        assert transactions[1].currency == "EUR"

    def test_parse_camt_no_ccy_attribute(self):
        """CAMT entries without Ccy attribute should have currency=None."""
        entries = (
            '<Ntry>'
            '<Amt>100.00</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-15</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Test</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._make_camt_xml(entries))

        assert len(transactions) == 1
        assert transactions[0].currency is None


# ═══════════════════════════════════════════════════════════════════════════
# IMPORT TRANSACTIONS WITH FX — INTEGRATION TESTS (mocked FX provider)
# ═══════════════════════════════════════════════════════════════════════════


async def _insert_fx_rate(session: AsyncSession, quote_currency: str, rate: Decimal, rate_date: date) -> None:
    """Insert a test FX rate (base=USD)."""
    fx = FxRate(base_currency="USD", quote_currency=quote_currency, date=rate_date, rate=rate, source="test")
    session.add(fx)
    await session.commit()


class TestImportTransactionsFx:
    """Tests for import_transactions with multi-currency and FX rate handling.

    All tests mock the external OER provider to avoid real API calls.
    """

    @pytest.mark.asyncio
    async def test_two_years_of_usd_rows_cost_one_fetch_per_month(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """A two-year backfill of USD rows in a BRL workspace is O(months), not O(days).

        Before issue #624 this was one provider call per distinct date (731);
        now only the first date of each month fetches and the rest of the month
        reads the closest stored rate.
        """
        from app.schemas.transaction import TransactionImport

        usd_account = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name="USD Card",
            type="credit_card",
            balance=Decimal("0.00"),
            currency="USD",
        )
        session.add(usd_account)
        await session.commit()

        calls: list[date] = []

        async def counting_sync(db: AsyncSession, target: date) -> int:
            calls.append(target)
            await _insert_fx_rate(db, "BRL", Decimal("5.0000000000"), target)
            return 1

        start = date(2024, 1, 1)
        days = (date(2026, 1, 1) - start).days
        txns = [
            TransactionImport(
                description=f"US purchase {offset}",
                amount=Decimal("10.00"),
                date=start + timedelta(days=offset),
                type="debit",
                currency="USD",
            )
            for offset in range(days)
        ]

        with patch("app.services.fx_rate_service.sync_rates", side_effect=counting_sync):
            imported, _, _, _ = await import_transactions(
                session, test_workspace.id, test_user.id, usd_account.id, txns, "csv",
            )

        assert imported == days
        assert len(calls) == 24  # one per month, not one per day

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_import_with_fx_rate_from_csv(self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account):
        """When CSV provides fx_rate, it should be used directly without calling FX service."""
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        txns = [
            TransactionImport(
                description="Amazon US",
                amount=Decimal("100.00"),
                date=date(2026, 1, 15),
                type="debit",
                currency="USD",
                fx_rate=Decimal("5.25"),
            ),
        ]

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "csv",
        )

        assert imported == 1
        assert skipped == 0

        # Verify the transaction was saved with correct FX fields
        result = await session.execute(
            select(Transaction).where(Transaction.description == "Amazon US")
        )
        tx = result.scalar_one()
        assert tx.currency == "USD"
        assert tx.fx_rate_used == Decimal("5.25")
        assert tx.amount_primary == Decimal("525.00")  # 100 * 5.25

        # Provider should NOT have been called since fx_rate was provided
        mock_provider.fetch_latest.assert_not_called()
        mock_provider.fetch_historical.assert_not_called()

    @pytest.mark.asyncio
    async def test_import_raw_payee_uses_workspace(self, session: AsyncSession, test_user: User, test_workspace, test_account: Account):
        from app.models.payee import Payee
        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport
        from sqlalchemy import select

        txns = [
            TransactionImport(
                description="Cafe memo",
                amount=Decimal("12.00"),
                date=date(2026, 1, 15),
                type="debit",
                currency=test_account.currency,
                payee_raw="Cafe",
            ),
        ]

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "ofx",
        )

        assert imported == 1
        assert skipped == 0
        payee = (await session.execute(select(Payee).where(Payee.name == "Cafe"))).scalar_one()
        tx = (await session.execute(select(Transaction).where(Transaction.payee_id == payee.id))).scalar_one()
        assert payee.workspace_id == test_workspace.id
        assert tx.workspace_id == test_workspace.id

    @pytest.mark.asyncio
    async def test_import_csv_preserves_notes_and_external_id(self, session: AsyncSession, test_user: User, test_workspace, test_account: Account):
        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport
        from sqlalchemy import select

        txns = [
            TransactionImport(
                description="Hardware Store",
                amount=Decimal("50.00"),
                date=date(2026, 2, 10),
                type="debit",
                currency=test_account.currency,
                external_id="ext_456",
                notes="Tools for repair",
            ),
        ]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "csv",
        )

        assert imported == 1
        tx = (await session.execute(select(Transaction).where(Transaction.external_id == "ext_456"))).scalar_one()
        assert tx.notes == "Tools for repair"
        assert tx.original_description == "Hardware Store"
        assert tx.description_is_rule_managed is False

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_import_foreign_currency_without_fx_rate_auto_converts(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """When no fx_rate is provided, stamp_primary_amount should auto-convert using DB rates."""
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        # Insert known FX rates so stamp_primary_amount can convert
        await _insert_fx_rate(session, "BRL", Decimal("5.0000"), date(2026, 1, 15))
        await _insert_fx_rate(session, "EUR", Decimal("0.9200"), date(2026, 1, 15))

        # Mock the provider to prevent real API calls during on-demand sync
        mock_provider.fetch_latest = AsyncMock(return_value={})
        mock_provider.fetch_historical = AsyncMock(return_value={})

        txns = [
            TransactionImport(
                description="Euro Store",
                amount=Decimal("100.00"),
                date=date(2026, 1, 15),
                type="debit",
                currency="EUR",
            ),
        ]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "csv",
        )

        assert imported == 1

        result = await session.execute(
            select(Transaction).where(Transaction.description == "Euro Store")
        )
        tx = result.scalar_one()
        assert tx.currency == "EUR"
        # stamp_primary_amount should have converted EUR -> BRL
        # Rate: EUR/USD = 0.92, BRL/USD = 5.00 => EUR->BRL = 5.00/0.92 ≈ 5.4348
        assert tx.amount_primary is not None
        assert float(tx.amount_primary) > 500  # 100 EUR * ~5.43 = ~543

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_import_uses_account_currency_as_default(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace,
    ):
        """When transaction has no currency, the account's currency should be used."""
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        # Create a USD account
        usd_account = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name="USD Checking",
            type="checking",
            balance=Decimal("5000.00"),
            currency="USD",
        )
        session.add(usd_account)
        await session.commit()
        await session.refresh(usd_account)

        # Insert FX rates for conversion
        await _insert_fx_rate(session, "BRL", Decimal("5.0000"), date(2026, 2, 10))

        mock_provider.fetch_latest = AsyncMock(return_value={})
        mock_provider.fetch_historical = AsyncMock(return_value={})

        txns = [
            TransactionImport(
                description="ATM Withdrawal",
                amount=Decimal("200.00"),
                date=date(2026, 2, 10),
                type="debit",
                # No currency set — should inherit from account
            ),
        ]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, usd_account.id, txns, "csv",
        )

        assert imported == 1

        result = await session.execute(
            select(Transaction).where(Transaction.description == "ATM Withdrawal")
        )
        tx = result.scalar_one()
        # Should have inherited USD from the account
        assert tx.currency == "USD"

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_import_brl_into_brl_account_no_fx(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Importing BRL transactions into a BRL account should not trigger FX conversion."""
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        txns = [
            TransactionImport(
                description="Supermercado",
                amount=Decimal("150.00"),
                date=date(2026, 3, 1),
                type="debit",
                # No currency — account is BRL, user primary is BRL
            ),
        ]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "csv",
        )

        assert imported == 1

        result = await session.execute(
            select(Transaction).where(Transaction.description == "Supermercado")
        )
        tx = result.scalar_one()
        assert tx.currency == "BRL"
        # For same-currency (BRL->BRL), amount_primary should equal amount
        # (stamp_primary_amount returns 1:1 for same currency)

        # Provider should NOT have been called for same-currency import
        mock_provider.fetch_latest.assert_not_called()
        mock_provider.fetch_historical.assert_not_called()

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_import_csv_currency_overrides_account_currency(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """CSV-provided currency should take priority over account currency."""
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        await _insert_fx_rate(session, "BRL", Decimal("5.0000"), date(2026, 3, 5))
        await _insert_fx_rate(session, "GBP", Decimal("0.7900"), date(2026, 3, 5))

        mock_provider.fetch_latest = AsyncMock(return_value={})
        mock_provider.fetch_historical = AsyncMock(return_value={})

        txns = [
            TransactionImport(
                description="London Hotel",
                amount=Decimal("300.00"),
                date=date(2026, 3, 5),
                type="debit",
                currency="GBP",  # Explicit currency from CSV, account is BRL
            ),
        ]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "csv",
        )

        assert imported == 1

        result = await session.execute(
            select(Transaction).where(Transaction.description == "London Hotel")
        )
        tx = result.scalar_one()
        # Currency from CSV should override account currency
        assert tx.currency == "GBP"
        assert tx.amount_primary is not None


# ═══════════════════════════════════════════════════════════════════════════
# CSV TYPE COLUMN TESTS
# ═══════════════════════════════════════════════════════════════════════════


class TestParseCsvTypeColumn:
    """Tests for explicit 'type' column support in parse_csv.

    Before this fix, parse_csv always derived type from the amount sign.
    Now, when a 'type' column is present with 'credit' or 'debit', it is
    used directly — enabling all-positive-amount CSVs (like Securo exports).
    """

    def test_explicit_type_column_overrides_amount_sign(self):
        """Positive amounts with type=debit should produce debit transactions."""
        csv_content = (
            "date,description,amount,type\n"
            "2026-01-05,Salario Dia 5,13311.00,credit\n"
            "2026-01-01,Financiamento Casa,577.00,debit\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2
        assert transactions[0].type == "credit"
        assert transactions[0].amount == Decimal("13311.00")
        assert transactions[1].type == "debit"
        assert transactions[1].amount == Decimal("577.00")

    def test_explicit_type_column_all_debit(self):
        """All-positive CSV with type=debit should not become credit."""
        csv_content = (
            "date,description,amount,type\n"
            "2026-01-01,Rent,1200.00,debit\n"
            "2026-01-02,Internet,119.00,debit\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert all(t.type == "debit" for t in transactions)

    def test_without_type_column_derives_from_sign(self):
        """Without a type column, backward-compatible sign-based derivation applies."""
        csv_content = (
            "date,description,amount\n"
            "2026-01-01,Expense,-100.00\n"
            "2026-01-02,Income,500.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert transactions[0].type == "debit"
        assert transactions[1].type == "credit"

    def test_unknown_type_value_falls_back_to_sign(self):
        """Unrecognized type values (not credit/debit) fall back to amount sign."""
        csv_content = (
            "date,description,amount,type\n"
            "2026-01-01,Expense,-100.00,unknown\n"
            "2026-01-02,Income,500.00,invalid\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert transactions[0].type == "debit"
        assert transactions[1].type == "credit"


class TestParseCsvTypeWords:
    """Words other than credit/debit in the type column.

    They give the direction only when no amount in the file is negative and the
    amounts are not being negated. Otherwise the sign decides, as before.
    """

    @staticmethod
    def _totals(rows, **options) -> tuple[Decimal, Decimal]:
        """(income, spending) of a file with these (amount, type) rows."""
        csv_content = "Data;Descrição;Valor;Tipo\n" + "".join(
            f"05/11/2026;Linha {i};{amount};{kind}\n" for i, (amount, kind) in enumerate(rows)
        )
        transactions, failed_rows = parse_csv(csv_content.encode("utf-8"), **options)
        assert failed_rows == []
        assert len(transactions) == len(rows)
        income = sum((t.amount for t in transactions if t.type == "credit"), Decimal("0"))
        spending = sum((t.amount for t in transactions if t.type == "debit"), Decimal("0"))
        return income, spending

    @pytest.mark.parametrize("money_in,money_out", [
        ("Crédito", "Débito"),
        ("CREDITO", " debito "),
        ("Crédit", "Débit"),
        ("Receita", "Despesa"),
        ("C", "D"),
        ("CR", "DR"),
        ("Entrada", "Saída"),
        ("ENTRADA", "saida"),
        ("Income", "Expense"),
        ("ingreso", "Egreso"),
        ("Receita", "Gasto"),
    ])
    def test_words_give_the_direction_of_unsigned_amounts(self, money_in, money_out):
        # Salary 5000 in; rent 1500 and groceries 400 out: 1500 + 400 = 1900.
        rows = [("5000,00", money_in), ("1500,00", money_out), ("400,00", money_out)]
        assert self._totals(rows) == (Decimal("5000"), Decimal("1900"))

    @pytest.mark.parametrize("credit_word,debit_word", [
        ("Crédito", "Débito"), ("Crédit", "Débit"), ("C", "D"), ("Entrada", "Saída"), ("Income", "Expense"),
    ])
    def test_signed_file_keeps_the_sign(self, credit_word, debit_word):
        # The words name the payment method here: 50 and 30 spent, 20 refunded.
        rows = [("-50,00", credit_word), ("-30,00", debit_word), ("20,00", debit_word)]
        assert self._totals(rows) == (Decimal("20"), Decimal("80"))

    @pytest.mark.parametrize("negative", ["-30,00", "(30,00)", "30,00 DR", "\u221230,00"])
    def test_one_negative_amount_makes_the_file_signed(self, negative):
        # The negative row comes last, so the whole column is read first.
        assert self._totals([("50,00", "Débito"), (negative, "Crédito")]) == (Decimal("50"), Decimal("30"))

    def test_zero_amount_does_not_make_the_file_signed(self):
        assert self._totals([("0,00", "Crédito"), ("30,00", "Débito")]) == (Decimal("0"), Decimal("30"))

    def test_placeholder_amount_does_not_make_the_file_signed(self):
        csv_content = (
            "Data;Descrição;Valor;Tipo\n"
            "05/11/2026;Aluguel;1500,00;Débito\n"
            "06/11/2026;Saldo;-;\n"
        )
        transactions, failed_rows = parse_csv(csv_content.encode("utf-8"))
        assert [t.type for t in transactions] == ["debit"]
        assert [f.error_reason for f in failed_rows] == ["invalid_amount"]

    def test_unknown_words_and_phrases_fall_back_to_the_sign(self):
        # "Débito automático" and "Pagamento" name how money moved, not which way.
        unknown = ["Compra no débito", "Cartão de crédito", "Pix", "Débitos", "CD", "", "Débito automático", "Pagamento"]
        assert self._totals([("10,00", word) for word in unknown]) == (Decimal("80"), Decimal("0"))
        # A known word beside them is still read.
        assert self._totals([("10,00", "Pix"), ("7,00", "Débito")]) == (Decimal("10"), Decimal("7"))

    def test_negating_the_amounts_ignores_the_words(self):
        rows = [("50,00", "Crédito"), ("30,00", "Débito")]
        assert self._totals(rows, flip_amount=True) == (Decimal("0"), Decimal("80"))
        signed = [("50,00", "Crédito"), ("-30,00", "Débito")]
        assert self._totals(signed, flip_amount=True) == (Decimal("30"), Decimal("50"))

    @pytest.mark.parametrize("flip_amount", [False, True])
    def test_english_words_always_win(self, flip_amount):
        rows = [("-50,00", "Credit"), ("30,00", "DEBIT"), ("10,00", "debit")]
        assert self._totals(rows, flip_amount=flip_amount) == (Decimal("50"), Decimal("40"))

    def test_xlsx_type_column_gives_the_direction_of_unsigned_amounts(self):
        cells = [["Data", "Descrição", "Valor", "Tipo"], ["05/11/2026", "Salario", "5000", "Entrada"],
                 ["06/11/2026", "Aluguel", "1500", "Saída"], ["07/11/2026", "Mercado", "400", "Expense"]]
        strings = [text for row in cells for text in row]
        rows_xml = "".join(
            f'<row r="{r + 1}">'
            + "".join(f'<c r="{"ABCD"[c]}{r + 1}" t="s"><v>{r * 4 + c}</v></c>' for c in range(4))
            + "</row>"
            for r in range(len(cells))
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{rows_xml}</sheetData></worksheet>"
        )
        transactions, failed_rows = parse_xlsx(_build_test_xlsx(sheet_xml, shared_strings=strings))
        assert failed_rows == []
        assert [(t.description, t.type, t.amount) for t in transactions] == [
            ("Salario", "credit", Decimal("5000")),
            ("Aluguel", "debit", Decimal("1500")),
            ("Mercado", "debit", Decimal("400")),
        ]

    def test_inflow_and_outflow_columns_ignore_the_words(self):
        csv_content = (
            "Data;Descrição;Entrou;Saiu;Tipo\n"
            "05/11/2026;Estorno;20,00;;Débito\n"
            "06/11/2026;Mercado;;50,00;Crédito\n"
        )
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"), inflow_column="Entrou", outflow_column="Saiu"
        )
        assert [(t.type, t.amount) for t in transactions] == [
            ("credit", Decimal("20.00")), ("debit", Decimal("50.00")),
        ]


# ═══════════════════════════════════════════════════════════════════════════
# CSV CATEGORY COLUMN TESTS
# ═══════════════════════════════════════════════════════════════════════════


class TestParseCsvCategoryColumn:
    """Tests for 'category' column support in parse_csv.

    The category column value is stored as category_name on TransactionImport
    and later resolved to a UUID by import_transactions.
    """

    def test_category_column_populates_category_name(self):
        """CSV with a category column should set category_name on each transaction."""
        csv_content = (
            "date,description,amount,type,currency,category\n"
            "2026-01-05,Salario Dia 5,13311.00,credit,BRL,Salário & Renda\n"
            "2026-01-01,Financiamento Casa,577.00,debit,BRL,Moradia\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 2
        assert transactions[0].category_name == "Salário & Renda"
        assert transactions[1].category_name == "Moradia"

    def test_without_category_column_leaves_none(self):
        """CSV without category column should leave category_name as None."""
        csv_content = (
            "date,description,amount\n"
            "2026-01-01,Grocery Store,-50.00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert transactions[0].category_name is None

    def test_empty_category_field_leaves_none(self):
        """An empty category field should result in category_name = None."""
        csv_content = (
            "date,description,amount,type,currency,category\n"
            "2026-01-01,Some Transaction,100.00,credit,BRL,\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert transactions[0].category_name is None

    def test_portuguese_categoria_column_detected(self):
        """Portuguese 'categoria' column should also be detected."""
        csv_content = (
            "data,descricao,valor,categoria\n"
            "01/01/2026,Supermercado,-150.00,Alimentação\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert len(transactions) == 1
        assert transactions[0].category_name == "Alimentação"


class TestParseCsvAccentedHeaders:
    """Brazilian bank exports write the Portuguese headers with accents."""

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "latin-1"])
    @pytest.mark.parametrize("desc_header", ["Descrição", "Histórico", "Lançamento"])
    def test_accented_description_header_is_detected(self, encoding, desc_header):
        csv_content = f"Data;{desc_header};Valor\n03/11/2026;Padaria São João;-25,50\n"
        transactions, failed = parse_csv(csv_content.encode(encoding))

        assert failed == []
        assert len(transactions) == 1
        assert transactions[0].description == "Padaria São João"
        assert transactions[0].amount == Decimal("25.50")
        assert transactions[0].type == "debit"

    def test_accented_notes_and_payee_headers_are_detected(self):
        csv_content = (
            "Data;Descrição;Valor;Observação;Beneficiário\n"
            "03/11/2026;Aluguel;-1500,00;Novembro;Imobiliária Sol\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert transactions[0].notes == "Novembro"
        assert transactions[0].payee_raw == "Imobiliária Sol"

    def test_a_plain_header_wins_over_an_accented_one_next_to_it(self):
        """A file holding both "Descrição" and "descricao" keeps reading the
        plain column, as it did before the folded match was added."""
        csv_content = (
            "Data;Descrição;descricao;Valor\n"
            "03/11/2026;Acentuada;Plana;-10,00\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert transactions[0].description == "Plana"

    def test_explicit_mapping_to_an_accented_header_still_works(self):
        csv_content = "Data;Histórico;Valor\n03/11/2026;Mercado;-10,00\n"
        transactions, _ = parse_csv(
            csv_content.encode("utf-8"), column_mapping={"description": "Histórico"}
        )

        assert transactions[0].description == "Mercado"


# ═══════════════════════════════════════════════════════════════════════════
# IMPORT TRANSACTIONS WITH CATEGORY RESOLUTION
# ═══════════════════════════════════════════════════════════════════════════


class TestImportTransactionsWithCategory:
    """Tests for category_name → category_id resolution in import_transactions."""

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_known_category_name_resolved_to_id(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """When category_name matches a user category, category_id should be set."""
        from app.models.category import Category
        from app.models.transaction import Transaction
        from sqlalchemy import select

        category = Category(
            id=uuid.uuid4(), user_id=test_user.id,
            name="Salário & Renda", icon="banknote", color="#16A34A",
        )
        session.add(category)
        await session.commit()

        from app.schemas.transaction import TransactionImport
        txns = [TransactionImport(
            description="Salario Dia 5",
            amount=Decimal("13311.00"),
            date=date(2026, 1, 5),
            type="credit",
            category_name="Salário & Renda",
        )]

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "import",
        )

        assert imported == 1
        assert skipped == 0

        tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Salario Dia 5")
        )).scalar_one()
        assert tx.category_id == category.id

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_unknown_category_name_leaves_uncategorized(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """When category_name has no match, category_id should be None."""
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        txns = [TransactionImport(
            description="Unknown Cat Transaction",
            amount=Decimal("100.00"),
            date=date(2026, 1, 10),
            type="debit",
            category_name="Categoria Inexistente",
        )]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "import",
        )

        assert imported == 1

        tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Unknown Cat Transaction")
        )).scalar_one()
        assert tx.category_id is None

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_hidden_category_name_leaves_uncategorized(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """A hidden category is withheld on import, as it is in the preview.

        The preview filters hidden categories out of its suggestion map. The
        final import used to build its own unfiltered map, so a CSV naming a
        hidden category still got it persisted, and the imported row disagreed
        with what the preview showed.
        """
        from app.models.category import Category
        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport
        from sqlalchemy import select

        hidden = Category(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Categoria Oculta", icon="eye-off", color="#64748B", is_hidden=True,
        )
        session.add(hidden)
        await session.commit()

        txns = [TransactionImport(
            description="Hidden Cat Transaction",
            amount=Decimal("42.00"),
            date=date(2026, 1, 11),
            type="debit",
            category_name="Categoria Oculta",
        )]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "import",
        )

        assert imported == 1
        tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Hidden Cat Transaction")
        )).scalar_one()
        assert tx.category_id is None

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_category_name_matches_case_insensitively(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Import matches category names the way the preview does."""
        from app.models.category import Category
        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport
        from sqlalchemy import select

        category = Category(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Alimentação", icon="utensils", color="#F97316",
        )
        session.add(category)
        await session.commit()

        txns = [TransactionImport(
            description="Case Insensitive Cat",
            amount=Decimal("18.00"),
            date=date(2026, 1, 12),
            type="debit",
            category_name="  alimentação  ",
        )]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "import",
        )

        assert imported == 1
        tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Case Insensitive Cat")
        )).scalar_one()
        assert tx.category_id == category.id

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_no_category_name_leaves_uncategorized(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """When category_name is None, category_id should be None."""
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        txns = [TransactionImport(
            description="No Cat Transaction",
            amount=Decimal("50.00"),
            date=date(2026, 1, 15),
            type="debit",
        )]

        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "import",
        )

        assert imported == 1

        tx = (await session.execute(
            select(Transaction).where(Transaction.description == "No Cat Transaction")
        )).scalar_one()
        assert tx.category_id is None

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_multiple_categories_resolved_correctly(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Multiple transactions with different categories should each resolve correctly."""
        from app.models.category import Category
        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport
        from sqlalchemy import select

        salary_cat = Category(
            id=uuid.uuid4(), user_id=test_user.id,
            name="Salário & Renda", icon="banknote", color="#16A34A",
        )
        housing_cat = Category(
            id=uuid.uuid4(), user_id=test_user.id,
            name="Moradia", icon="house", color="#8B5CF6",
        )
        session.add(salary_cat)
        session.add(housing_cat)
        await session.commit()

        txns = [
            TransactionImport(
                description="Salario",
                amount=Decimal("13311.00"),
                date=date(2026, 1, 5),
                type="credit",
                category_name="Salário & Renda",
            ),
            TransactionImport(
                description="Financiamento",
                amount=Decimal("577.00"),
                date=date(2026, 1, 1),
                type="debit",
                category_name="Moradia",
            ),
            TransactionImport(
                description="Unknown",
                amount=Decimal("100.00"),
                date=date(2026, 1, 2),
                type="debit",
                category_name="Categoria Inexistente",
            ),
        ]

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "import",
        )

        assert imported == 3
        assert skipped == 0

        salary_tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Salario")
        )).scalar_one()
        housing_tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Financiamento")
        )).scalar_one()
        unknown_tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Unknown")
        )).scalar_one()

        assert salary_tx.category_id == salary_cat.id
        assert housing_tx.category_id == housing_cat.id
        assert unknown_tx.category_id is None

    @pytest.mark.asyncio
    @patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
    async def test_end_to_end_parse_and_import_with_type_and_category(
        self, mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Full flow: parse_csv reads type+category columns, import_transactions resolves them."""
        from app.models.category import Category
        from app.models.transaction import Transaction
        from sqlalchemy import select

        salary_cat = Category(
            id=uuid.uuid4(), user_id=test_user.id,
            name="Salário & Renda", icon="banknote", color="#16A34A",
        )
        housing_cat = Category(
            id=uuid.uuid4(), user_id=test_user.id,
            name="Moradia", icon="house", color="#8B5CF6",
        )
        session.add(salary_cat)
        session.add(housing_cat)
        await session.commit()

        csv_content = (
            "date,description,amount,type,currency,category\n"
            "2026-01-05,Salario Dia 5,13311.00,credit,BRL,Salário & Renda\n"
            "2026-01-01,Financiamento Casa,577.00,debit,BRL,Moradia\n"
        )
        transactions, _ = parse_csv(csv_content.encode("utf-8"))

        assert transactions[0].type == "credit"
        assert transactions[1].type == "debit"
        assert transactions[0].category_name == "Salário & Renda"
        assert transactions[1].category_name == "Moradia"

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, transactions, "import",
        )

        assert imported == 2
        assert skipped == 0

        salary_tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Salario Dia 5")
        )).scalar_one()
        housing_tx = (await session.execute(
            select(Transaction).where(Transaction.description == "Financiamento Casa")
        )).scalar_one()

        assert salary_tx.type == "credit"
        assert salary_tx.category_id == salary_cat.id
        assert housing_tx.type == "debit"
        assert housing_tx.category_id == housing_cat.id


def _daily_fees(*days: int) -> list:
    """One FEE row per day of January 2026, all under the same FITID."""
    from app.schemas.transaction import TransactionImport

    return [
        TransactionImport(
            description="FEE",
            amount=Decimal("2.00"),
            date=date(2026, 1, day),
            type="debit",
            external_id="FITID-FEE",
        )
        for day in days
    ]


async def _import_before_offset_fix(session, workspace, user, account, rows) -> None:
    """Import rows as an OFX import from before #1671, whose dates were the
    UTC day ofxparse gave (what migration 125 marks)."""
    from sqlalchemy import update

    from app.models.import_log import ImportLog

    await import_transactions(session, workspace.id, user.id, account.id, rows, "ofx")
    await session.execute(
        update(ImportLog)
        .where(ImportLog.account_id == account.id)
        .values(ofx_utc_dates=True)
    )


class TestOfxInstallmentDedup:
    """Brazilian credit-card installments share one FITID across all monthly
    statements (issue #98). Deduplication must consider the date so that
    later monthly imports still register the next installment."""

    @pytest.mark.asyncio
    async def test_same_external_id_different_dates_both_imported(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select

        first = [
            TransactionImport(
                description="Nimbus Stay - Parcela 1/6",
                amount=Decimal("100.00"),
                date=date(2025, 12, 15),
                type="debit",
                external_id="PURCHASE_ABC123",
            ),
        ]
        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, first, "ofx",
        )
        assert imported == 1
        assert skipped == 0

        second = [
            TransactionImport(
                description="Nimbus Stay - Parcela 2/6",
                amount=Decimal("100.00"),
                date=date(2026, 1, 15),
                type="debit",
                external_id="PURCHASE_ABC123",  # bank reuses purchase FITID
            ),
        ]
        imported2, skipped2, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, second, "ofx",
        )
        assert imported2 == 1
        assert skipped2 == 0

        rows = (await session.execute(
            select(Transaction).where(Transaction.external_id == "PURCHASE_ABC123")
        )).scalars().all()
        assert len(rows) == 2
        assert {tx.date for tx in rows} == {date(2025, 12, 15), date(2026, 1, 15)}

    @pytest.mark.asyncio
    async def test_same_external_id_same_date_dedups(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Re-importing the same OFX file must still dedup — same FITID + same
        date is the strict duplicate case."""
        from app.schemas.transaction import TransactionImport

        txn = TransactionImport(
            description="Padaria",
            amount=Decimal("12.50"),
            date=date(2026, 2, 10),
            type="debit",
            external_id="DEDUP_ME",
        )
        await import_transactions(session, test_workspace.id, test_user.id, test_account.id, [txn], "ofx")
        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn, txn.model_copy()],
            "ofx",
        )
        assert imported == 0
        assert skipped == 2

    @pytest.mark.asyncio
    async def test_same_external_id_one_day_apart_dedups(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """A row imported before OFX offsets were dropped can sit one day
        earlier. Re-importing the statement must not duplicate it."""
        from app.schemas.transaction import TransactionImport

        txn = TransactionImport(
            description="CARD PAYMENT",
            amount=Decimal("10.00"),
            date=date(2026, 1, 14),
            type="debit",
            external_id="FITID-TZ",
        )
        await _import_before_offset_fix(session, test_workspace, test_user, test_account, [txn])
        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn.model_copy(update={"date": date(2026, 1, 15)})],
            "ofx",
        )
        assert imported == 0
        assert skipped == 1

    @pytest.mark.asyncio
    async def test_same_external_id_one_day_apart_in_one_statement_both_imported(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """A recurring fee the bank reports under one FITID on consecutive days
        is two charges. The one-day window only reaches earlier imports, so both
        rows land, and re-importing the same statement skips both."""
        from sqlalchemy import select

        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport

        fees = [
            TransactionImport(
                description="FEE",
                amount=Decimal("2.00"),
                date=day,
                type="debit",
                external_id="FITID-FEE",
            )
            for day in (date(2026, 1, 14), date(2026, 1, 15))
        ]
        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, fees, "ofx"
        )
        assert imported == 2
        assert skipped == 0

        stored = await session.execute(
            select(Transaction.date)
            .where(
                Transaction.account_id == test_account.id,
                Transaction.external_id == "FITID-FEE",
            )
            .order_by(Transaction.date)
        )
        assert stored.scalars().all() == [date(2026, 1, 14), date(2026, 1, 15)]

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, fees, "ofx"
        )
        assert imported == 0
        assert skipped == 2

    @pytest.mark.asyncio
    async def test_overlapping_statement_keeps_next_day_fee_under_same_fitid(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """#388: the next statement overlaps the previous one and repeats a
        daily fee's FITID. The fee of the new day is a new charge, not the
        previous day's row one day off."""
        from sqlalchemy import select

        from app.models.transaction import Transaction

        first, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id,
            _daily_fees(14, 15), "ofx",
        )
        assert first == 2

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id,
            _daily_fees(14, 15, 16), "ofx",
        )
        assert (imported, skipped) == (1, 2)

        # A statement that starts the day after the last one ended.
        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id,
            _daily_fees(17), "ofx",
        )
        assert (imported, skipped) == (1, 0)

        stored = await session.execute(
            select(Transaction.date)
            .where(Transaction.account_id == test_account.id)
            .order_by(Transaction.date)
        )
        assert [d.day for d in stored.scalars()] == [14, 15, 16, 17]

    @pytest.mark.asyncio
    async def test_legacy_row_one_day_off_still_dedups_next_to_new_imports(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """The one-day window keeps reaching rows of an import parsed before
        the offset fix, even once newer imports sit on the same account."""
        legacy = _daily_fees(14)[0].model_copy(update={"external_id": "FITID-OLD"})
        await _import_before_offset_fix(
            session, test_workspace, test_user, test_account, [legacy]
        )
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id,
            _daily_fees(10, 11), "ofx",
        )

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id,
            [legacy.model_copy(update={"date": date(2026, 1, 15)})] + _daily_fees(12),
            "ofx",
        )
        assert (imported, skipped) == (1, 1)

    @pytest.mark.asyncio
    async def test_same_external_id_same_date_different_amounts_all_imported(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Some banks reuse one FITID for several entries on the same day
        (issue #911). Each distinct amount must be imported, and re-importing
        the same file must still skip all of them."""
        from app.schemas.transaction import TransactionImport

        rows = [
            TransactionImport(
                description=memo,
                amount=Decimal(amount),
                date=date(2026, 7, 1),
                type="credit",
                external_id="101.820.900.050.894",
            )
            for memo, amount in [
                ("Rende Facil 1", "1.72"),
                ("Rende Facil 2", "3.04"),
                ("Rende Facil 3", "2.85"),
            ]
        ]
        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, rows, "ofx",
        )
        assert imported == 3
        assert skipped == 0

        imported2, skipped2, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [r.model_copy() for r in rows],
            "ofx",
        )
        assert imported2 == 0
        assert skipped2 == 3


class TestCsvDuplicateDetectionToggle:
    @pytest.mark.asyncio
    async def test_csv_identical_new_rows_remain_distinct(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        from app.schemas.transaction import TransactionImport

        row = TransactionImport(
            description="Coffee Shop",
            amount=Decimal("8.50"),
            date=date(2026, 6, 15),
            type="debit",
        )
        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [row, row.model_copy()],
            "csv",
        )

        assert (imported, skipped) == (2, 0)

    @pytest.mark.asyncio
    async def test_csv_exact_match_consumes_one_synced_row_once(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport

        session.add(Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            external_id="provider-coffee",
            description="Coffee Shop",
            amount=Decimal("8.50"),
            date=date(2026, 6, 15),
            type="debit",
            source="sync",
            status="posted",
        ))
        await session.commit()

        row = TransactionImport(
            description="Coffee Shop",
            amount=Decimal("8.50"),
            date=date(2026, 6, 15),
            type="debit",
        )
        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [row, row.model_copy()],
            "csv",
        )

        assert (imported, skipped) == (1, 1)

    @pytest.mark.asyncio
    async def test_csv_payee_match_consumes_one_synced_row_once(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        from app.models.transaction import Transaction
        from app.schemas.transaction import TransactionImport

        synced = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            external_id="provider-spotify",
            description="SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            payee="Spotify",
            amount=Decimal("12.99"),
            date=date(2026, 6, 15),
            type="debit",
            source="sync",
            status="posted",
        )
        session.add(synced)
        await session.commit()

        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [
                TransactionImport(
                    description="Spotify",
                    payee_raw="Spotify",
                    amount=Decimal("12.99"),
                    date=date(2026, 6, 16),
                    type="debit",
                ),
                TransactionImport(
                    description="Spotify",
                    payee_raw="Spotify",
                    amount=Decimal("12.99"),
                    date=date(2026, 6, 16),
                    type="debit",
                ),
            ],
            "csv",
        )

        assert (imported, skipped) == (1, 1)

    @pytest.mark.asyncio
    async def test_csv_detect_duplicates_false_allows_duplicates(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        from app.schemas.transaction import TransactionImport

        txn = TransactionImport(
            description="CSV DUP TOGGLE",
            amount=Decimal("42.00"),
            date=date(2026, 3, 10),
            type="debit",
        )

        await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "csv",
            detected_format="csv",
            detect_duplicates=False,
        )
        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "csv",
            detected_format="csv",
            detect_duplicates=False,
        )
        assert imported == 1
        assert skipped == 0

    @pytest.mark.asyncio
    async def test_xlsx_detect_duplicates_false_allows_duplicates(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        from app.schemas.transaction import TransactionImport

        txn = TransactionImport(
            description="XLSX DUP TOGGLE",
            amount=Decimal("42.00"),
            date=date(2026, 3, 10),
            type="debit",
        )

        await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "import",
            detected_format="xlsx",
            detect_duplicates=False,
        )
        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "import",
            detected_format="xlsx",
            detect_duplicates=False,
        )
        assert imported == 1
        assert skipped == 0

    @pytest.mark.asyncio
    async def test_non_csv_ignores_toggle_and_still_dedups(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        from app.schemas.transaction import TransactionImport

        txn = TransactionImport(
            description="OFX DUP",
            amount=Decimal("15.00"),
            date=date(2026, 3, 11),
            type="debit",
            external_id="OFX_DUP_01",
        )

        await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "ofx",
            detected_format="ofx",
            detect_duplicates=False,
        )
        imported, skipped, _, _ = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "ofx",
            detected_format="ofx",
            detect_duplicates=False,
        )
        assert imported == 0
        assert skipped == 1

    @staticmethod
    def _camt_transfers(*transfers: tuple[str, ...]) -> list:
        """Money in, 50.00 on one day, for each (sender, receiver[, text])."""
        entries = ''.join(
            '<Ntry><Amt Ccy="EUR">50.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-01</Dt></BookgDt><NtryDtls><TxDtls><RltdPties>'
            f'<Dbtr><Nm>{sender}</Nm></Dbtr><Cdtr><Nm>{receiver}</Nm></Cdtr></RltdPties>'
            f'{"".join(f"<RmtInf><Ustrd>{text}</Ustrd></RmtInf>" for text in texts)}'
            '</TxDtls></NtryDtls></Ntry>'
            for sender, receiver, *texts in transfers
        )
        transactions, _ = parse_camt(
            f'<Document><BkToCstmrStmt><Stmt>{entries}</Stmt></BkToCstmrStmt></Document>'.encode()
        )
        return transactions

    @classmethod
    def _camt_transfers_named_before(cls, *transfers: tuple[str, ...]) -> list:
        """The same, as read when entries were named after the receiver."""
        return [
            t.model_copy(update={"description": names[-1], "previous_description": None})
            for t, names in zip(cls._camt_transfers(*transfers), transfers)
        ]

    @pytest.mark.asyncio
    async def test_camt_reimport_finds_rows_named_after_the_account_holder(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Entries imported before they were named after the counterparty."""
        def statement(*senders: str) -> list:
            return self._camt_transfers(*((sender, "Me") for sender in senders))

        async def run(transactions: list) -> tuple[int, int]:
            imported, skipped, _, _ = await import_transactions(
                session, test_workspace.id, test_user.id, test_account.id,
                transactions, "camt", detected_format="camt",
            )
            return imported, skipped

        before = self._camt_transfers_named_before(("Ann", "Me"), ("Bob", "Me"))
        assert await run(before) == (2, 0)

        assert await run(statement("Ann", "Bob")) == (0, 2)
        # A third payment of the same amount and day is a new one, and the
        # name it gets now comes first when all three are read again.
        assert await run(statement("Cleo", "Ann", "Bob")) == (1, 2)
        assert await run(statement("Ann", "Bob", "Cleo")) == (0, 3)

    @pytest.mark.asyncio
    async def test_camt_reimport_finds_rows_without_an_original_description(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
    ):
        """Rows from before the original description was kept have none."""
        from sqlalchemy import update

        from app.models.transaction import Transaction

        transfers = [("Ann", "Me"), ("Bob", "Me")]
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id,
            self._camt_transfers_named_before(*transfers), "camt", detected_format="camt",
        )
        await session.execute(
            update(Transaction)
            .where(Transaction.account_id == test_account.id)
            .values(original_description=None)
        )
        await session.commit()

        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id,
            self._camt_transfers(*transfers), "camt", detected_format="camt",
        )
        assert (imported, skipped) == (0, 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backwards", [False, True])
    @pytest.mark.parametrize(
        "transfers",
        [
            [("Bob Miller", "Joint account"), ("Ann Miller", "Bob Miller")],
            [("Bob", "Joint"), ("Ann", "Bob"), ("Dan", "Ann")],
            [("Ann", "Me"), ("Bob", "Me", "Ann")],
        ],
        ids=["two", "three in a row", "the text of another"],
    )
    async def test_camt_reimport_when_an_earlier_name_is_another_entrys_name_now(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
        transfers, backwards,
    ):
        """One entry has the name that another was stored under."""
        if backwards:
            transfers = transfers[::-1]
        statement = self._camt_transfers(*transfers)

        async def run(transactions: list) -> tuple[int, int]:
            imported, skipped, _, _ = await import_transactions(
                session, test_workspace.id, test_user.id, test_account.id,
                transactions, "camt", detected_format="camt",
            )
            return imported, skipped

        assert await run(self._camt_transfers_named_before(*transfers)) == (len(transfers), 0)
        assert await run(statement) == (0, len(transfers))
        # A third payment is still a new one.
        more = statement + self._camt_transfers(("Cleo", "Joint"))
        assert await run(more) == (1, len(transfers))
        assert await run(more) == (0, len(transfers) + 1)


class TestApplyRuleEngineCorrectly:
    @pytest.mark.asyncio
    async def test_should_not_override_category(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account
    ):
        from app.schemas.transaction import TransactionImport
        from app.schemas.rule import RuleCreate, RuleCondition, RuleAction
        from app.services.rule_service import create_rule
        from app.models.transaction import Transaction
        from sqlalchemy import select
        from app.services.category_service import create_default_categories

        test_categories = await create_default_categories(session, test_user.id)

        data = RuleCreate(
            name="My Rule",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="contains", value="NOOVERRIDE")],
            actions=[RuleAction(op="set_category", value=str(test_categories[2].id))],
            priority=10,
        )
        await create_rule(session, test_workspace.id, test_user.id, data)

        txn = TransactionImport(
            description="NOOVERRIDE",
            amount=Decimal("15.00"),
            date=date(2026, 3, 11),
            type="debit",
            suggested_category_id = test_categories[1].id
        )

        imported, _, _, import_log_id = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "ofx",
            detected_format="ofx",
            detect_duplicates=False,
        )

        result = await session.execute(
            select(Transaction).where(Transaction.import_id == import_log_id)
        )
        txn = result.scalar_one()
        assert imported == 1
        assert txn.category_id == test_categories[1].id
    
    @pytest.mark.asyncio
    async def test_should_set_category_from_rule_when_no_suggested(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account
    ):
        from app.schemas.transaction import TransactionImport
        from app.schemas.rule import RuleCreate, RuleCondition, RuleAction
        from app.services.rule_service import create_rule
        from app.models.transaction import Transaction
        from sqlalchemy import select
        from app.services.category_service import create_default_categories

        test_categories = await create_default_categories(session, test_user.id)
        data = RuleCreate(
            name="My Rule",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="contains", value="SETCAT")],
            actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
            priority=10,
        )

        await create_rule(session, test_workspace.id, test_user.id, data)

        txn = TransactionImport(
            description="SETCAT",
            amount=Decimal("15.00"),
            date=date(2026, 3, 11),
            type="debit",
            suggested_category_id = None
        )

        imported, _, _, import_log_id = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "ofx",
            detected_format="ofx",
            detect_duplicates=False,
        )

        result = await session.execute(
            select(Transaction).where(Transaction.import_id == import_log_id)
        )
        txn = result.scalar_one()

        assert imported == 1
        assert txn.category_id == test_categories[1].id
    
    @pytest.mark.asyncio
    async def test_should_set_payee_but_not_override_category(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account
    ):
        from app.models.payee import Payee
        from app.schemas.transaction import TransactionImport
        from app.schemas.rule import RuleCreate, RuleCondition, RuleAction
        from app.services.rule_service import create_rule
        from app.models.transaction import Transaction
        from sqlalchemy import select
        from app.services.category_service import create_default_categories

        test_categories = await create_default_categories(session, test_user.id)
        payee = Payee(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name="Uber",
            type="merchant",
        )

        session.add(payee)
        await session.commit()
        await session.refresh(payee)

        cat_rule = RuleCreate(
            name="My Rule",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="contains", value="SETCAT")],
            actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
            priority=10,
        )
        data = RuleCreate(
            name="Uber Payee Rule",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="contains", value="PAYEECAT")],
            actions=[RuleAction(op="set_payee", value=str(payee.id))],
            priority=10,
        )
        await create_rule(session, test_workspace.id, test_user.id, data)
        await create_rule(session, test_workspace.id, test_user.id, cat_rule)


        txn = TransactionImport(
            description="PAYEECAT",
            amount=Decimal("25.00"),
            date=date(2026, 3, 12),
            type="debit",
            suggested_category_id=test_categories[2].id,
        )
        imported, _, _, import_log_id = await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [txn],
            "ofx",
            detected_format="ofx",
            detect_duplicates=False,
        )

        result = await session.execute(
            select(Transaction).where(Transaction.import_id == import_log_id)
        )
        tx = result.scalar_one()

        assert imported == 1
        assert tx.payee_id == payee.id
        assert tx.category_id == test_categories[2].id


class TestForceUncategorized:
    """Tests for force_uncategorized flag preventing category assignment."""

    @pytest.mark.asyncio
    async def test_force_uncategorized_ignores_suggestion(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account
    ):
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from app.models.category import Category
        from sqlalchemy import select

        cat = Category(
            id=uuid.uuid4(), user_id=test_user.id,
            name="Groceries", icon="cart", color="#16A34A",
        )
        session.add(cat)
        await session.commit()

        txn = TransactionImport(
            description="FORCE UNCATEGORIZED",
            amount=Decimal("50.00"),
            date=date(2026, 4, 1),
            type="debit",
            suggested_category_id=cat.id,
            force_uncategorized=True,
        )

        imported, _, _, import_log_id = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, [txn], "import",
        )

        assert imported == 1

        tx = (await session.execute(
            select(Transaction).where(Transaction.import_id == import_log_id)
        )).scalar_one()
        assert tx.category_id is None

    @pytest.mark.asyncio
    async def test_force_uncategorized_prevents_rule_override(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account
    ):
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select
        from app.services.category_service import create_default_categories
        from app.schemas.rule import RuleCreate, RuleCondition, RuleAction
        from app.services.rule_service import create_rule

        test_categories = await create_default_categories(session, test_user.id)

        data = RuleCreate(
            name="Force Cat Rule",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="contains", value="FORCED")],
            actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
            priority=10,
        )
        await create_rule(session, test_workspace.id, test_user.id, data)

        txn = TransactionImport(
            description="FORCED NO CAT",
            amount=Decimal("30.00"),
            date=date(2026, 4, 2),
            type="debit",
            suggested_category_id=test_categories[0].id,
            force_uncategorized=True,
        )

        imported, _, _, import_log_id = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, [txn], "import",
        )

        assert imported == 1

        tx = (await session.execute(
            select(Transaction).where(Transaction.import_id == import_log_id)
        )).scalar_one()
        assert tx.category_id is None

    @pytest.mark.asyncio
    async def test_force_uncategorized_still_applies_payee_rules(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account
    ):
        from app.models.payee import Payee
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from sqlalchemy import select
        from app.services.category_service import create_default_categories
        from app.schemas.rule import RuleCreate, RuleCondition, RuleAction
        from app.services.rule_service import create_rule

        test_categories = await create_default_categories(session, test_user.id)

        payee = Payee(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name="Test Merchant",
            type="merchant",
        )
        session.add(payee)
        await session.commit()
        await session.refresh(payee)

        data = RuleCreate(
            name="Payee + Cat Rule",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="contains", value="PAYEEFORCE")],
            actions=[
                RuleAction(op="set_payee", value=str(payee.id)),
                RuleAction(op="set_category", value=str(test_categories[1].id)),
            ],
            priority=10,
        )
        await create_rule(session, test_workspace.id, test_user.id, data)

        txn = TransactionImport(
            description="PAYEEFORCE TXN",
            amount=Decimal("75.00"),
            date=date(2026, 4, 3),
            type="debit",
            suggested_category_id=test_categories[0].id,
            force_uncategorized=True,
        )

        imported, _, _, import_log_id = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, [txn], "import",
        )

        assert imported == 1

        tx = (await session.execute(
            select(Transaction).where(Transaction.import_id == import_log_id)
        )).scalar_one()
        assert tx.category_id is None
        assert tx.payee_id == payee.id

    @pytest.mark.asyncio
    async def test_without_force_uncategorized_suggestion_is_used(
        self, session: AsyncSession, test_user: User, test_workspace, test_account: Account
    ):
        from app.schemas.transaction import TransactionImport
        from app.models.transaction import Transaction
        from app.models.category import Category
        from sqlalchemy import select

        cat = Category(
            id=uuid.uuid4(), user_id=test_user.id,
            name="Transport", icon="car", color="#3B82F6",
        )
        session.add(cat)
        await session.commit()

        txn = TransactionImport(
            description="NORMAL TXN",
            amount=Decimal("40.00"),
            date=date(2026, 4, 4),
            type="debit",
            suggested_category_id=cat.id,
        )

        imported, _, _, import_log_id = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, [txn], "import",
        )

        assert imported == 1

        tx = (await session.execute(
            select(Transaction).where(Transaction.import_id == import_log_id)
        )).scalar_one()
        assert tx.category_id == cat.id


@pytest.mark.asyncio
@patch("app.services.fx_rate_service.OpenExchangeRatesProvider", new_callable=_RateProviderFactoryStub)
async def test_import_tolerates_duplicate_external_id_rows(
    mock_provider, session: AsyncSession, test_user: User, test_workspace, test_account: Account,
):
    """Two existing rows sharing (account_id, external_id, date) must not crash
    the importer's duplicate check. Regression for the MultipleResultsFound
    crash: the incoming charge is skipped as a duplicate, no exception raised.
    """
    from app.models.transaction import Transaction
    from app.schemas.transaction import TransactionImport
    from sqlalchemy import select

    d = date(2026, 1, 15)
    for _ in range(2):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, account_id=test_account.id,
            external_id="FITID-DUP", description="SPOTIFY", amount=Decimal("23.90"),
            date=d, type="debit", source="ofx",
        ))
    await session.commit()

    txns = [TransactionImport(
        description="SPOTIFY", amount=Decimal("23.90"), date=d,
        type="debit", external_id="FITID-DUP",
    )]

    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, txns, "ofx",
        detected_format="ofx",
    )

    assert imported == 0
    assert skipped == 1
    remaining = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == test_account.id,
            Transaction.external_id == "FITID-DUP",
        )
    )).scalars().all()
    assert len(remaining) == 2


@pytest.mark.asyncio
async def test_import_external_id_reconciles_matching_synced_transaction(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account,
):
    from app.models.transaction import Transaction
    from app.schemas.transaction import TransactionImport

    session.add(Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        external_id="provider-id",
        description="Music subscription",
        original_description="SPOTIFY",
        amount=Decimal("23.90"),
        date=date(2026, 1, 15),
        type="debit",
        source="sync",
    ))
    await session.commit()

    imported, skipped, _, _ = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [TransactionImport(
            external_id="ofx-fitid",
            description="SPOTIFY",
            amount=Decimal("23.90"),
            date=date(2026, 1, 15),
            type="debit",
        )],
        "ofx",
        detected_format="ofx",
    )

    assert imported == 0
    assert skipped == 1


def test_normalize_amount_swiss_single_quotes():
    from app.services.import_service import normalize_amount
    assert normalize_amount("1'050.45") == "1050.45"
    assert normalize_amount("-2'416.70") == "-2416.70"
    assert normalize_amount("5'400") == "5400"


def test_parse_csv_returns_failed_rows():
    from app.services.import_service import parse_csv
    csv_content = (
        "date,description,amount,currency\n"
        "2026-08-01,Valid,-10.00,CHF\n"
        "invalid_date,Invalid Date,-10.00,CHF\n"
        "2026-08-03,Invalid Amount,invalid_val,CHF\n"
    )
    transactions, failed_rows = parse_csv(csv_content.encode("utf-8"))
    assert len(transactions) == 1
    assert len(failed_rows) == 2
    assert failed_rows[0].line_number == 3
    assert failed_rows[0].error_reason == "invalid_date"
    assert failed_rows[0].raw_value == "invalid_date"
    assert failed_rows[0].description == "Invalid Date"
    assert failed_rows[1].line_number == 4
    assert failed_rows[1].error_reason == "invalid_amount"
    assert failed_rows[1].raw_value == "invalid_val"
    assert failed_rows[1].description == "Invalid Amount"


def test_parse_csv_reports_short_rows_instead_of_raising():
    """A row with fewer cells than the header is reported, not fatal.

    csv.DictReader leaves the missing cells as None, so every .strip() on them
    used to raise and the API turned that into a 400 for the whole file. One
    malformed row is exactly what failed_rows exists to describe.
    """
    from app.services.import_service import parse_csv
    csv_content = (
        "date,description,amount\n"
        "2026-08-01,Valid,-10.00\n"
        "2026-08-02,Missing amount\n"
        "2026-08-03\n"
        "invalid_date\n"
    )
    transactions, failed_rows = parse_csv(csv_content.encode("utf-8"))

    assert len(transactions) == 1
    assert len(failed_rows) == 3
    assert failed_rows[0].line_number == 3
    assert failed_rows[0].description == "Missing amount"
    assert failed_rows[0].error_reason == "invalid_amount"
    # A cell the row never had reads as empty, never as None.
    assert failed_rows[1].line_number == 4
    assert failed_rows[1].description == ""
    assert failed_rows[2].line_number == 5
    assert failed_rows[2].error_reason == "invalid_date"
    assert failed_rows[2].raw_value == "invalid_date"


def test_parse_csv_comma_thousands_inferred_per_column():
    from app.services.import_service import parse_csv
    csv_content = (
        "Date,Transaction Type,Amount,Description\n"
        '2026-08-01,Credit,"375,000.00",SALARY\n'
        '2026-08-02,Debit,"25,000",TRANSFER\n'
        '2026-08-03,DEBIT,"1,500.50",AIRTIME\n'
        '2026-08-05,debit,"3,000",POS\n'
    )
    transactions, failed_rows = parse_csv(csv_content.encode("utf-8"))

    assert failed_rows == []
    assert [t.amount for t in transactions] == [
        Decimal("375000.00"), Decimal("25000"), Decimal("1500.50"), Decimal("3000"),
    ]
    assert [t.type for t in transactions] == ["credit", "debit", "debit", "debit"]


def test_parse_csv_comma_thousands_only_column():
    from app.services.import_service import parse_csv
    csv_content = (
        "date,description,amount\n"
        '2026-08-02,Transfer,"-25,000"\n'
        '2026-08-03,Salary,"1,234,567"\n'
    )
    transactions, _ = parse_csv(csv_content.encode("utf-8"))
    assert [t.amount for t in transactions] == [Decimal("25000"), Decimal("1234567")]
    assert [t.type for t in transactions] == ["debit", "credit"]


def test_parse_csv_brazilian_column_still_parses():
    from app.services.import_service import parse_csv
    csv_content = (
        "data;descricao;valor\n"
        "01/08/2026;Mercado;-1.234,56\n"
        "02/08/2026;Padaria;-12,50\n"
        "03/08/2026;Aluguel;-2.000\n"
    )
    transactions, _ = parse_csv(csv_content.encode("utf-8"))
    assert [t.amount for t in transactions] == [
        Decimal("1234.56"), Decimal("12.50"), Decimal("2000"),
    ]
    assert all(t.type == "debit" for t in transactions)


def test_parse_csv_zero_comma_is_decimal():
    from app.services.import_service import parse_csv
    csv_content = 'date,description,amount\n2026-08-01,Fee,"0,125"\n'
    transactions, _ = parse_csv(csv_content.encode("utf-8"))
    assert transactions[0].amount == Decimal("0.125")


def test_parse_csv_strips_currency_symbols_and_codes():
    from app.services.import_service import parse_csv
    csv_content = (
        "date,description,amount\n"
        "2026-08-01,A,$40.00\n"
        "2026-08-02,B,NGN 2300.50\n"
        "2026-08-03,C,USD 10\n"
        "2026-08-04,D,-₦1500.00\n"
    )
    transactions, failed_rows = parse_csv(csv_content.encode("utf-8"))
    assert failed_rows == []
    assert [t.amount for t in transactions] == [
        Decimal("40.00"), Decimal("2300.50"), Decimal("10"), Decimal("1500.00"),
    ]
    assert transactions[3].type == "debit"


def test_normalize_amount_currency_and_separators():
    from app.services.import_service import normalize_amount
    assert normalize_amount("$40.00") == "40.00"
    assert normalize_amount("€12,50") == "12.50"
    assert normalize_amount("NGN 2,300.50") == "2300.50"
    assert normalize_amount("₦1,500.00") == "1500.00"
    assert normalize_amount("USD 10") == "10"
    assert normalize_amount("12,50 EUR") == "12.50"
    assert normalize_amount("R$ 1.234,56") == "1234.56"
    assert normalize_amount("-$40.00") == "-40.00"
    assert normalize_amount("(12.50)") == "-12.50"
    assert normalize_amount("25,000", ".") == "25000"
    assert normalize_amount("0,125", ".") == "0.125"
    assert normalize_amount("1.234", ",") == "1234"
    # Without a column hint the per-cell behaviour is unchanged.
    assert normalize_amount("0,125") == "0.125"
    assert normalize_amount("12,50") == "12.50"
    # Two or more comma groups and no dot can only be a grouped number.
    assert normalize_amount("1,125,000") == "1125000"
    assert normalize_amount("-1,125,000") == "-1125000"
    assert normalize_amount("1,2345,678") == "1.2345.678"


def test_grouped_amount_beside_zero_comma_cell():
    """A "0," cell leaves the column without a hint; "1,125,000" still reads as grouped."""
    from app.services.import_service import infer_decimal_separator, normalize_amount
    column = ["0,125", "1,125,000"]
    separator = infer_decimal_separator(column)
    assert [normalize_amount(cell, separator) for cell in column] == ["0.125", "1125000"]


def test_infer_decimal_separator():
    from app.services.import_service import infer_decimal_separator
    assert infer_decimal_separator(["25,000", "1,500.50"]) == "."
    assert infer_decimal_separator(["1.234,56", "12,50"]) == ","
    assert infer_decimal_separator(["25,000", "3,000"]) == "."
    assert infer_decimal_separator(["0,125"]) is None
    # A "0," cell is not a grouped number, so "1,125" beside it is not one either.
    assert infer_decimal_separator(["0,125", "1,125"]) is None
    assert infer_decimal_separator(["10", ""]) is None


def test_parse_csv_dr_cr_and_unicode_minus_keep_the_sign():
    from app.services.import_service import parse_csv
    csv_content = (
        "date,description,amount\n"
        "2026-08-01,Card,100.00 DR\n"
        "2026-08-02,Refund,50.00 CR\n"
        "2026-08-03,Fee,\u221240.00\n"
        "2026-08-04,Costa Rica,CRC 10.00\n"
    )
    transactions, failed_rows = parse_csv(csv_content.encode("utf-8"))
    assert failed_rows == []
    assert [(t.type, t.amount) for t in transactions] == [
        ("debit", Decimal("100.00")),
        ("credit", Decimal("50.00")),
        ("debit", Decimal("40.00")),
        ("credit", Decimal("10.00")),
    ]


def test_normalize_amount_dr_cr_markers():
    from app.services.import_service import normalize_amount
    assert normalize_amount("1,234.56DR") == "-1234.56"
    assert normalize_amount("-10.00 CR") == "10.00"
    assert normalize_amount("10.00 XDR") == "10.00"
    assert normalize_amount("\u20131.50") == "-1.50"


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_status", ["posted", "pending"])
async def test_import_suggestions_evaluate_status_as_posted(
    session: AsyncSession, test_user, test_workspace, test_categories, rule_status: str,
):
    from app.models.rule import Rule
    from app.schemas.transaction import TransactionImport
    from app.services.import_service import enrich_with_category_suggestions

    category = test_categories[0]
    session.add(Rule(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Status category",
        conditions_op="and",
        conditions=[{"field": "status", "op": "equals", "value": rule_status}],
        actions=[{"op": "set_category", "value": str(category.id)}],
        is_active=True,
    ))
    await session.commit()
    transactions = [TransactionImport(
        description="Coffee", amount=Decimal("12.34"), date=date(2025, 4, 15), type="debit",
    )]

    preview = await enrich_with_category_suggestions(session, test_workspace.id, transactions)

    assert preview[0].suggested_category_id == (category.id if rule_status == "posted" else None)
    assert preview[0].suggested_category_name == (
        category.name if rule_status == "posted" else None
    )


@pytest.mark.asyncio
async def test_import_suggestions_seed_csv_category_for_category_conditions(
    session: AsyncSession, test_user, test_workspace,
):
    from app.models.category import Category
    from app.models.category_group import CategoryGroup
    from app.models.rule import Rule
    from app.schemas.transaction import TransactionImport
    from app.services.import_service import enrich_with_category_suggestions

    housing = CategoryGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Housing", icon="home", color="#336699",
    )
    session.add(housing)
    await session.flush()

    rent = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        group_id=housing.id, name="Rent", icon="home", color="#336699",
    )
    misc = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Misc", icon="tag", color="#666666",
    )
    override_cat = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Special Housing", icon="star", color="#009966",
    )
    session.add_all([rent, misc, override_cat])
    await session.flush()

    session.add_all([
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Fallback non-rent to Misc",
            conditions_op="and",
            conditions=[{"field": "category_id", "op": "not_equals", "value": str(rent.id)}],
            actions=[{"op": "set_category", "value": str(misc.id)}],
            priority=0,
            is_active=True,
        ),
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Override housing landlord",
            conditions_op="and",
            conditions=[
                {"field": "category_group_id", "op": "equals", "value": str(housing.id)},
                {"field": "description", "op": "contains", "value": "LANDLORD"},
            ],
            actions=[{"op": "set_category", "value": str(override_cat.id)}],
            priority=1,
            is_active=True,
        ),
    ])
    await session.commit()

    transactions = [
        TransactionImport(
            description="APARTMENT FEE", amount=Decimal("1500.00"),
            date=date(2025, 4, 15), type="debit", category_name="Rent",
        ),
        TransactionImport(
            description="LANDLORD PAYMENT", amount=Decimal("1500.00"),
            date=date(2025, 4, 16), type="debit", category_name="Rent",
        ),
        TransactionImport(
            description="CORNER STORE", amount=Decimal("25.00"),
            date=date(2025, 4, 17), type="debit", category_name=None,
        ),
    ]

    preview = await enrich_with_category_suggestions(session, test_workspace.id, transactions)

    # Row labeled Rent skips the `category_id not_equals Rent` rule and keeps Rent.
    assert preview[0].suggested_category_id == rent.id
    assert preview[0].suggested_category_name == "Rent"
    # Row labeled Rent matches `category_group_id equals Housing` and a set_category rule still wins.
    assert preview[1].suggested_category_id == override_cat.id
    assert preview[1].suggested_category_name == "Special Housing"
    # Uncategorized row still matches `category_id not_equals Rent` and gets Misc.
    assert preview[2].suggested_category_id == misc.id
    assert preview[2].suggested_category_name == "Misc"


@pytest.mark.asyncio
async def test_import_transactions_seed_csv_category_for_category_conditions(
    session: AsyncSession, test_user, test_workspace, test_account,
):
    """Confirming a CSV import without a user-selected category_id must seed
    rules with the file's category, matching preview: category conditions see
    the CSV category, a matching set_category rule still overrides it, no-match
    rows keep the CSV category, and explicit user choices or force_uncategorized
    are preserved."""
    from sqlalchemy import select

    from app.models.category import Category
    from app.models.category_group import CategoryGroup
    from app.models.rule import Rule
    from app.models.transaction import Transaction
    from app.schemas.transaction import TransactionImport

    housing = CategoryGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Housing", icon="home", color="#336699",
    )
    session.add(housing)
    await session.flush()

    rent = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        group_id=housing.id, name="Rent", icon="home", color="#336699",
    )
    misc = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Misc", icon="tag", color="#666666",
    )
    override_cat = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Special Housing", icon="star", color="#009966",
    )
    manual_cat = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Manual Pick", icon="check", color="#996600",
    )
    session.add_all([rent, misc, override_cat, manual_cat])
    await session.flush()

    session.add_all([
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Fallback non-rent to Misc",
            conditions_op="and",
            conditions=[{"field": "category_id", "op": "not_equals", "value": str(rent.id)}],
            actions=[{"op": "set_category", "value": str(misc.id)}],
            priority=0,
            is_active=True,
        ),
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Override housing landlord",
            conditions_op="and",
            conditions=[
                {"field": "category_group_id", "op": "equals", "value": str(housing.id)},
                {"field": "description", "op": "contains", "value": "LANDLORD"},
            ],
            actions=[{"op": "set_category", "value": str(override_cat.id)}],
            priority=1,
            is_active=True,
        ),
    ])
    await session.commit()

    # Frontend sends category_name without suggested_category_id, and sets
    # category_id only when the user explicitly picked a category.
    rows = [
        TransactionImport(
            description="APARTMENT FEE", amount=Decimal("1500.00"),
            date=date(2025, 4, 15), type="debit", category_name="Rent",
        ),
        TransactionImport(
            description="LANDLORD PAYMENT", amount=Decimal("1500.00"),
            date=date(2025, 4, 16), type="debit", category_name="Rent",
        ),
        TransactionImport(
            description="CORNER STORE", amount=Decimal("25.00"),
            date=date(2025, 4, 17), type="debit", category_name=None,
        ),
        TransactionImport(
            description="LANDLORD MANUAL", amount=Decimal("1500.00"),
            date=date(2025, 4, 18), type="debit", category_name="Rent",
            category_id=manual_cat.id,
        ),
        TransactionImport(
            description="APARTMENT UNCAT", amount=Decimal("1500.00"),
            date=date(2025, 4, 19), type="debit", category_name="Rent",
            force_uncategorized=True,
        ),
    ]

    imported, skipped, _, import_id = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows,
        "csv", detected_format="csv",
    )

    assert (imported, skipped) == (5, 0)
    stored = {
        tx.description: tx.category_id
        for tx in (
            await session.scalars(
                select(Transaction).where(Transaction.import_id == import_id)
            )
        ).all()
    }
    assert stored["APARTMENT FEE"] == rent.id
    assert stored["LANDLORD PAYMENT"] == override_cat.id
    assert stored["CORNER STORE"] == misc.id
    assert stored["LANDLORD MANUAL"] == manual_cat.id
    assert stored["APARTMENT UNCAT"] is None


@pytest.mark.asyncio
async def test_import_csv_seed_keeps_recurring_split_ahead_of_csv_fallback(
    session: AsyncSession, test_user, test_workspace, test_account,
):
    """A CSV row matching a split recurring bill must keep the bill's split
    ahead of the CSV category fallback when no rule assigns a category, while a
    matching `set_category` rule (even setting the same category as the CSV)
    still wins over the split."""
    from sqlalchemy import select

    from app.models.category import Category
    from app.models.recurring_transaction import RecurringTransaction
    from app.models.recurring_transaction_category_line import (
        RecurringTransactionCategoryLine,
    )
    from app.models.rule import Rule
    from app.models.transaction import Transaction
    from app.models.transaction_category_line import TransactionCategoryLine
    from app.schemas.transaction import TransactionImport

    rent = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Rent", icon="home", color="#336699",
    )
    utilities = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Utilities", icon="zap", color="#cc8800",
    )
    misc = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Misc", icon="tag", color="#666666",
    )
    session.add_all([rent, utilities, misc])
    await session.flush()

    day = date(2025, 5, 1)
    split_bill = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="APARTMENT BUNDLE", amount=Decimal("1000.00"),
        currency=test_account.currency, type="debit",
        frequency="monthly", start_date=day, next_occurrence=day,
        has_category_lines=True,
    )
    split_bill_rule = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="LOCKED RENT BILL", amount=Decimal("900.00"),
        currency=test_account.currency, type="debit",
        frequency="monthly", start_date=day, next_occurrence=day,
        has_category_lines=True,
    )
    session.add_all([split_bill, split_bill_rule])
    await session.flush()

    session.add_all([
        RecurringTransactionCategoryLine(
            workspace_id=test_workspace.id, recurring_transaction_id=split_bill.id,
            category_id=rent.id, amount=Decimal("800.00"),
            share_type="percent", share_pct=Decimal("80.00"), position=0,
        ),
        RecurringTransactionCategoryLine(
            workspace_id=test_workspace.id, recurring_transaction_id=split_bill.id,
            category_id=utilities.id, amount=Decimal("200.00"),
            share_type="percent", share_pct=Decimal("20.00"), position=1,
        ),
        RecurringTransactionCategoryLine(
            workspace_id=test_workspace.id, recurring_transaction_id=split_bill_rule.id,
            category_id=rent.id, amount=Decimal("700.00"),
            share_type="percent", share_pct=Decimal("77.78"), position=0,
        ),
        RecurringTransactionCategoryLine(
            workspace_id=test_workspace.id, recurring_transaction_id=split_bill_rule.id,
            category_id=utilities.id, amount=Decimal("200.00"),
            share_type="percent", share_pct=Decimal("22.22"), position=1,
        ),
        # Non-rent fallback rule must NOT fire on either Rent-labeled row.
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Fallback non-rent",
            conditions_op="and",
            conditions=[{"field": "category_id", "op": "not_equals", "value": str(rent.id)}],
            actions=[{"op": "set_category", "value": str(misc.id)}],
            priority=0,
            is_active=True,
        ),
        # Note-only rule matching the seeded CSV category must still run without
        # blocking the recurring split.
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Tag rent rows",
            conditions_op="and",
            conditions=[{"field": "category_id", "op": "equals", "value": str(rent.id)}],
            actions=[{"op": "append_notes", "value": "#rent-csv"}],
            priority=1,
            is_active=True,
        ),
        # Explicit set_category rule (even to the same Rent category) must win
        # over the recurring split.
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Force rent on locked bill",
            conditions_op="and",
            conditions=[{"field": "description", "op": "contains", "value": "LOCKED RENT"}],
            actions=[{"op": "set_category", "value": str(rent.id)}],
            priority=2,
            is_active=True,
        ),
    ])
    await session.commit()

    imported, skipped, _, import_id = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [
            TransactionImport(
                description="APARTMENT BUNDLE", amount=Decimal("1000.00"),
                date=day, type="debit", category_name="Rent",
            ),
            TransactionImport(
                description="LOCKED RENT BILL", amount=Decimal("900.00"),
                date=day, type="debit", category_name="Rent",
            ),
        ],
        "csv",
        detected_format="csv",
    )
    assert (imported, skipped) == (2, 0)

    by_desc = {
        tx.description: tx
        for tx in (
            await session.scalars(
                select(Transaction).where(Transaction.import_id == import_id)
            )
        ).all()
    }
    bundle_tx = by_desc["APARTMENT BUNDLE"]
    assert bundle_tx.recurring_transaction_id == split_bill.id
    assert bundle_tx.has_category_lines is True
    assert bundle_tx.category_id is None
    assert bundle_tx.notes == "#rent-csv"
    bundle_lines = (
        await session.scalars(
            select(TransactionCategoryLine)
            .where(TransactionCategoryLine.transaction_id == bundle_tx.id)
            .order_by(TransactionCategoryLine.position)
        )
    ).all()
    assert [(line.category_id, line.amount) for line in bundle_lines] == [
        (rent.id, Decimal("800.00")),
        (utilities.id, Decimal("200.00")),
    ]

    locked_tx = by_desc["LOCKED RENT BILL"]
    assert locked_tx.recurring_transaction_id == split_bill_rule.id
    assert locked_tx.has_category_lines is False
    assert locked_tx.category_id == rent.id
    assert locked_tx.notes == "#rent-csv"


@pytest.mark.asyncio
async def test_import_csv_split_row_evaluates_category_and_group_conditions(
    session: AsyncSession, test_user, test_workspace, test_account,
):
    """Importing a CSV row that carries its own split (`category_lines`) must
    expose those split category IDs to both `preview_rules_for_transaction`
    (placeholder matching) and `apply_rules_to_transaction` (new rows), while
    still preventing `set_category` rules from replacing the split."""
    from sqlalchemy import select

    from app.models.category import Category
    from app.models.category_group import CategoryGroup
    from app.models.recurring_transaction import RecurringTransaction
    from app.models.rule import Rule
    from app.models.transaction import Transaction
    from app.models.transaction_category_line import TransactionCategoryLine
    from app.schemas.transaction import ImportCategoryLine, TransactionImport

    housing = CategoryGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Housing", icon="home", color="#336699",
    )
    session.add(housing)
    await session.flush()

    rent = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        group_id=housing.id, name="Rent", icon="home", color="#336699",
    )
    utilities = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Utilities", icon="zap", color="#cc8800",
    )
    misc = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Misc", icon="tag", color="#666666",
    )
    session.add_all([rent, utilities, misc])
    await session.flush()

    day = date(2025, 6, 1)
    recurring = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="MONTHLY HOUSING", amount=Decimal("1000.00"),
        currency=test_account.currency, type="debit",
        frequency="monthly", start_date=day, next_occurrence=day,
    )
    session.add(recurring)
    await session.flush()
    placeholder = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id,
        recurring_transaction_id=recurring.id,
        description="MONTHLY HOUSING", amount=Decimal("1000.00"),
        currency=test_account.currency, date=day, type="debit",
        source="recurring", status="pending",
    )
    session.add(placeholder)

    session.add_all([
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Ignore non-rent rows",
            conditions_op="and",
            conditions=[{"field": "category_id", "op": "not_equals", "value": str(rent.id)}],
            actions=[{"op": "ignore"}],
            priority=0,
            is_active=True,
        ),
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Tag rent rows",
            conditions_op="and",
            conditions=[{"field": "category_id", "op": "equals", "value": str(rent.id)}],
            actions=[{"op": "append_notes", "value": "#rent"}],
            priority=1,
            is_active=True,
        ),
        Rule(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name="Tag housing group and attempt recategorize",
            conditions_op="and",
            conditions=[
                {"field": "category_group_id", "op": "equals", "value": str(housing.id)}
            ],
            actions=[
                {"op": "append_notes", "value": "#housing"},
                {"op": "set_category", "value": str(misc.id)},
            ],
            priority=2,
            is_active=True,
        ),
    ])
    await session.commit()

    export_split_lines = [
        ImportCategoryLine(category_name="Rent", amount=Decimal("850.00")),
        ImportCategoryLine(category_name="Utilities", amount=Decimal("200.00")),
    ]
    placeholder_split_lines = [
        ImportCategoryLine(category_name="Rent", amount=Decimal("800.00")),
        ImportCategoryLine(category_name="Utilities", amount=Decimal("200.00")),
    ]
    imported, skipped, _, import_id = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [
            TransactionImport(
                description="SPLIT EXPORT ROW", amount=Decimal("1050.00"),
                date=date(2025, 6, 10), type="debit", category_lines=export_split_lines,
            ),
            TransactionImport(
                description="MONTHLY HOUSING", amount=Decimal("1000.00"),
                external_id="csv-housing-june",
                date=day, type="debit", category_lines=placeholder_split_lines,
            ),
        ],
        "csv",
        detected_format="csv",
    )
    assert (imported, skipped) == (2, 0)

    rows = {
        tx.description: tx
        for tx in (
            await session.scalars(
                select(Transaction).where(Transaction.import_id == import_id)
            )
        ).all()
    }
    assert rows["MONTHLY HOUSING"].id == placeholder.id
    expected_rent = {
        "SPLIT EXPORT ROW": Decimal("850.00"),
        "MONTHLY HOUSING": Decimal("800.00"),
    }
    for desc, rent_amount in expected_rent.items():
        tx = rows[desc]
        assert tx.is_ignored is False
        assert tx.has_category_lines is True
        assert tx.category_id is None
        assert tx.notes is not None and "#rent" in tx.notes and "#housing" in tx.notes
        lines = (
            await session.scalars(
                select(TransactionCategoryLine)
                .where(TransactionCategoryLine.transaction_id == tx.id)
                .order_by(TransactionCategoryLine.position)
            )
        ).all()
        assert [(line.category_id, line.amount) for line in lines] == [
            (rent.id, rent_amount),
            (utilities.id, Decimal("200.00")),
        ]


@pytest.mark.asyncio
async def test_import_posted_status_rule_applies_to_matched_recurring_placeholder(
    session: AsyncSession, test_user, test_workspace, test_account, test_categories,
):
    from sqlalchemy import select

    from app.models.recurring_transaction import RecurringTransaction
    from app.models.rule import Rule
    from app.models.transaction import Transaction
    from app.schemas.transaction import TransactionImport

    day = date(2025, 4, 15)
    category = test_categories[0]
    recurring = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        description="Coffee", amount=Decimal("12.34"), currency=test_account.currency,
        type="debit", frequency="monthly", start_date=day, next_occurrence=day,
    )
    session.add(recurring)
    await session.flush()
    placeholder = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
        recurring_transaction_id=recurring.id, description="Coffee", amount=Decimal("12.34"),
        currency=test_account.currency, date=day, type="debit", source="recurring", status="pending",
    )
    session.add(placeholder)
    session.add(Rule(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Posted coffee",
        conditions_op="and",
        conditions=[{"field": "status", "op": "equals", "value": "posted"}],
        actions=[
            {"op": "set_category", "value": str(category.id)},
            {"op": "append_notes", "value": "Rule applied"},
        ],
        is_active=True,
    ))
    await session.commit()
    transaction = TransactionImport(
        description="Coffee", external_id="statement-coffee", amount=Decimal("12.34"),
        currency=test_account.currency, date=day, type="debit",
    )

    imported, skipped, _, import_id = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, [transaction],
        "ofx", detected_format="ofx",
    )

    assert (imported, skipped) == (1, 0)
    rows = (await session.scalars(
        select(Transaction).where(Transaction.import_id == import_id)
    )).all()
    assert [row.id for row in rows] == [placeholder.id]
    assert rows[0].status == "posted"
    assert rows[0].source == "ofx"
    assert rows[0].category_id == category.id
    assert rows[0].notes == "Rule applied"


# ---------------------------------------------------------------------------
# QIF and CAMT records reported instead of dropped (issue #850)
# ---------------------------------------------------------------------------


class TestCamtCdtDbtIndValidation:
    """A CAMT entry whose CdtDbtInd is neither CRDT nor DBIT is not a
    direction: importing it as a debit would flip the amount's sign, so the
    entry is skipped like the other malformed ones (issue #850)."""

    def _wrap(self, entries: str) -> bytes:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">'
            '<BkToCstmrStmt><Stmt>'
            f'{entries}'
            '</Stmt></BkToCstmrStmt>'
            '</Document>'
        ).encode("utf-8")

    def test_invalid_indicator_skipped(self):
        entries = (
            '<Ntry><Amt Ccy="BRL">100.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-16</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Valid credit</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
            '<Ntry><Amt Ccy="BRL">200.00</Amt>'
            '<CdtDbtInd>CREDIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-17</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Wrong word</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._wrap(entries))
        assert [t.description for t in transactions] == ["Valid credit"]
        assert transactions[0].type == "credit"
        assert [r.error_reason for r in failed_rows] == ["invalid_direction"]
        assert failed_rows[0].description == "Wrong word"
        assert failed_rows[0].raw_value == "CREDIT"

    def test_missing_indicator_skipped(self):
        entries = (
            '<Ntry><Amt Ccy="BRL">300.00</Amt>'
            '<BookgDt><Dt>2026-01-18</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>No direction</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._wrap(entries))
        assert transactions == []
        # A missing indicator is no direction either, and it now shows up
        # in the preview instead of vanishing.
        assert [r.error_reason for r in failed_rows] == ["invalid_direction"]
        assert failed_rows[0].description == "No direction"

    def test_missing_amount_reported(self):
        entries = (
            '<Ntry><CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-18</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>No amount</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._wrap(entries))
        assert transactions == []
        assert [r.error_reason for r in failed_rows] == ["no_amount"]

    def test_bad_amount_reported(self):
        entries = (
            '<Ntry><Amt Ccy="BRL">abc</Amt>'
            '<CdtDbtInd>DBIT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-18</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Bad amount</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._wrap(entries))
        assert transactions == []
        assert [r.error_reason for r in failed_rows] == ["invalid_amount"]
        assert failed_rows[0].raw_value == "abc"

    def test_bad_date_reported(self):
        entries = (
            '<Ntry><Amt Ccy="BRL">100.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>not-a-date</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Bad date</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._wrap(entries))
        assert transactions == []
        assert [r.error_reason for r in failed_rows] == ["invalid_date"]
        assert failed_rows[0].raw_value == "not-a-date"

    def test_pending_entries_stay_silent(self):
        # PDNG entries are deliberately invisible (they reappear as BOOK);
        # they must not show up as failed rows.
        entries = (
            '<Ntry><Sts><Cd>PDNG</Cd></Sts>'
            '<Amt Ccy="BRL">100.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-18</Dt></BookgDt>'
            '</Ntry>'
            '<Ntry><Sts><Cd>BOOK</Cd></Sts>'
            '<Amt Ccy="BRL">100.00</Amt>'
            '<CdtDbtInd>CRDT</CdtDbtInd>'
            '<BookgDt><Dt>2026-01-18</Dt></BookgDt>'
            '<NtryDtls><TxDtls><RmtInf><Ustrd>Settled</Ustrd></RmtInf></TxDtls></NtryDtls>'
            '</Ntry>'
        )
        transactions, failed_rows = parse_camt(self._wrap(entries))
        assert [t.description for t in transactions] == ["Settled"]
        assert failed_rows == []


class TestQifMalformedRecords:
    """QIF records that used to be dropped or silently resolved now come
    back as failed rows (issue #850)."""

    def test_conflicting_amount_fields_reported(self):
        qif_content = (
            "!Type:bank\n"
            "Date:January 2026\n"
            "^\n"
            "D01/15/2026\n"
            "T100.00\n"
            "U-200.00\n"
            "PConflict\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert transactions == []
        assert [r.error_reason for r in failed_rows] == ["conflicting_amount"]
        assert failed_rows[0].description == "Conflict"
        assert failed_rows[0].raw_value == "100.00, -200.00"

    def test_repeated_same_amount_still_imports(self):
        qif_content = (
            "!Type:bank\n"
            "^\n"
            "D01/15/2026\n"
            "T100.00\n"
            "T100.00\n"
            "PRepeat\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].amount == Decimal("100.00")
        assert failed_rows == []

    def test_unparseable_amount_reported(self):
        qif_content = (
            "!Type:bank\n"
            "^\n"
            "D01/21/2026\n"
            "Tbad\n"
            "PBad value\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert transactions == []
        assert [r.error_reason for r in failed_rows] == ["invalid_amount"]
        assert failed_rows[0].raw_value == "bad"
        # line_number points at the record start (its D tag), line 3
        assert failed_rows[0].line_number == 3

    def test_missing_date_reported(self):
        qif_content = (
            "!Type:bank\n"
            "^\n"
            "T50.00\n"
            "PNo date\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert transactions == []
        assert [r.error_reason for r in failed_rows] == ["invalid_date"]
        assert failed_rows[0].description == "No date"

    def test_missing_amount_reported(self):
        qif_content = (
            "!Type:bank\n"
            "^\n"
            "D01/15/2026\n"
            "PNo money\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert transactions == []
        assert [r.error_reason for r in failed_rows] == ["no_amount"]

    def test_preamble_stays_silent(self):
        # The file preamble ("!Type:bank", "Date:January 2026" - whose tag
        # looks like a date line but is not) must not be reported.
        qif_content = (
            "!Type:bank\n"
            "Date:January 2026\n"
            "^\n"
            "D01/15/2026\n"
            "T-250.00\n"
            "PElectric Company\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert len(transactions) == 1
        assert transactions[0].description == "Electric Company"
        assert failed_rows == []

    def test_good_file_unchanged_with_line_numbers(self):
        qif_content = (
            "!Type:bank\n"
            "^\n"
            "D01/15/2026\n"
            "T-250.00\n"
            "PElectric Company\n"
            "^\n"
            "D01/16/2026\n"
            "T-30.00\n"
            "PMilk store\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert [t.description for t in transactions] == ["Electric Company", "Milk store"]
        assert failed_rows == []

    def test_account_header_blocks_are_not_records(self):
        # An account header block reuses transaction tags ("TBank" is the
        # account type), so it must be skipped, not reported as a failed
        # row with an invalid date.
        qif_content = (
            "!Option:AutoSwitch\n"
            "!Account\n"
            "NChecking\n"
            "TBank\n"
            "^\n"
            "!Clear:AutoSwitch\n"
            "!Account\n"
            "NChecking\n"
            "TBank\n"
            "^\n"
            "!Type:Bank\n"
            "D01/15/2026\n"
            "T-250.00\n"
            "PElectric Company\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert [t.description for t in transactions] == ["Electric Company"]
        assert failed_rows == []

    def test_category_list_blocks_are_not_records(self):
        qif_content = (
            "!Type:Cat\n"
            "NGroceries\n"
            "DFood and supplies\n"
            "E\n"
            "^\n"
            "!Type:Memorized\n"
            "KC\n"
            "T-50.00\n"
            "PGym\n"
            "^\n"
            "!Type:Bank\n"
            "D01/15/2026\n"
            "T-250.00\n"
            "PElectric Company\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert [t.description for t in transactions] == ["Electric Company"]
        assert failed_rows == []

    def test_caret_inside_a_field_does_not_split_the_record(self):
        # "^" only ends a record on a line of its own; inside a payee or memo
        # it is text. A malformed record after it still gets its own line.
        qif_content = (
            "!Type:Bank\n"
            "D01/15/2026\n"
            "T-250.00\n"
            "PSTORE ^A^B^\n"
            "MRef ^ 42\n"
            "^\n"
            "D01/16/2026\n"
            "Tbad\n"
            "PBad value\n"
            "^\n"
        )
        transactions, failed_rows = parse_qif(qif_content.encode("utf-8"))
        assert [t.description for t in transactions] == ["STORE ^A^B^"]
        assert transactions[0].amount == Decimal("250.00")
        assert [(r.error_reason, r.line_number) for r in failed_rows] == [
            ("invalid_amount", 7),
        ]


class TestCamtFailedRowLineNumbers:
    """CAMT failed rows carry the line of the entry's <Ntry> tag, matching
    the "Line" column of the preview."""

    def test_line_points_at_the_entry(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">\n'
            '  <BkToCstmrStmt>\n'
            '    <Stmt>\n'
            '      <Ntry>\n'
            '        <Amt Ccy="EUR">10.00</Amt>\n'
            '        <CdtDbtInd>DBIT</CdtDbtInd>\n'
            '        <BookgDt><Dt>2026-01-15</Dt></BookgDt>\n'
            '      </Ntry>\n'
            '      <Ntry>\n'
            '        <Amt Ccy="EUR">20.00</Amt>\n'
            '        <CdtDbtInd>XXXX</CdtDbtInd>\n'
            '        <BookgDt><Dt>2026-01-16</Dt></BookgDt>\n'
            '        <NtryDtls><TxDtls><RmtInf><Ustrd>Second</Ustrd></RmtInf></TxDtls></NtryDtls>\n'
            '      </Ntry>\n'
            '    </Stmt>\n'
            '  </BkToCstmrStmt>\n'
            '</Document>\n'
        ).encode("utf-8")
        transactions, failed_rows = parse_camt(xml)
        assert len(transactions) == 1
        assert [(r.description, r.line_number) for r in failed_rows] == [("Second", 10)]


# ---------------------------------------------------------------------------
# Split-mode amount and fx_rate validation (issue #850)
# ---------------------------------------------------------------------------


class TestSplitModeValidation:
    """Split inflow/outflow columns must report bad rows, not import them."""

    CSV = (
        "date,description,inflow,outflow\n"
        "2026-01-10,Salary,1000,\n"
        "2026-01-11,Rent,,800\n"
        "2026-01-12,Bad inflow,abc,\n"
        "2026-01-13,Bad outflow,,xyz\n"
        "2026-01-14,Both filled,5,7\n"
        "2026-01-15,Neither filled,,\n"
    )

    def _parse(self):
        return parse_csv(
            self.CSV.encode("utf-8"), inflow_column="inflow", outflow_column="outflow"
        )

    def test_good_rows_still_import(self):
        transactions, _ = self._parse()
        assert [(t.description, t.type, t.amount) for t in transactions] == [
            ("Salary", "credit", Decimal("1000")),
            ("Rent", "debit", Decimal("800")),
        ]

    def test_bad_rows_are_reported_row_by_row(self):
        _, failed = self._parse()
        assert [(f.description, f.error_reason, f.raw_value) for f in failed] == [
            ("Bad inflow", "invalid_amount", "inflow: abc"),
            ("Bad outflow", "invalid_amount", "outflow: xyz"),
            ("Both filled", "ambiguous_amount", "inflow: 5, outflow: 7"),
            ("Neither filled", "no_amount", "inflow: , outflow: "),
        ]


class TestCsvFxRateValidation:
    """A typed fx_rate that is not a rate must fail the row, not vanish."""

    CSV = (
        "date,description,amount,currency,fx_rate\n"
        "2026-01-10,USD wire,100,USD,5.4\n"
        "2026-01-11,Bad rate,100,USD,abc\n"
        "2026-01-12,Negative rate,100,USD,-1\n"
        "2026-01-13,Blank rate,100,BRL,   \n"
        "2026-01-14,Zero rate,100,BRL,0\n"
        "2026-01-15,Empty rate,100,BRL,\n"
    )

    def _parse(self):
        return parse_csv(self.CSV.encode("utf-8"))

    def test_valid_rate_kept(self):
        transactions, _ = self._parse()
        assert transactions[0].description == "USD wire"
        assert transactions[0].currency == "USD"
        assert transactions[0].fx_rate == Decimal("5.4")

    def test_blank_or_zero_rate_means_no_rate(self):
        # Rows in the account's own currency often leave the column blank,
        # pad it with spaces, or fill it with 0: none of them is a bad rate.
        transactions, _ = self._parse()
        rest = [(t.description, t.fx_rate) for t in transactions[1:]]
        assert rest == [("Blank rate", None), ("Zero rate", None), ("Empty rate", None)]

    def test_bad_rates_reported(self):
        _, failed = self._parse()
        assert [(f.description, f.error_reason) for f in failed] == [
            ("Bad rate", "invalid_fx_rate"),
            ("Negative rate", "invalid_fx_rate"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_marker", [True, False])
async def test_restoring_an_old_backup_marks_its_ofx_imports_as_utc_dated(
    client, session: AsyncSession, auth_headers, test_user: User, test_workspace,
    test_account: Account, keep_marker: bool,
):
    """A backup written before migration 125 has no marker, so its OFX imports
    come from the old parser and keep the one-day FITID window; a newer backup
    keeps the marker it carries."""
    import io
    import json
    import zipfile

    from sqlalchemy import select

    from app.models.import_log import ImportLog

    await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, _daily_fees(14), "ofx",
        filename="fees.ofx", detected_format="ofx",
    )
    await session.commit()

    archive = await client.get("/api/export/backup", headers=auth_headers)
    assert archive.status_code == 200
    edited = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive.content)) as source, zipfile.ZipFile(edited, "w") as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename.rsplit("/", 1)[-1] == "import_logs.json":
                rows = json.loads(data)
                assert rows and all(row["ofx_utc_dates"] is False for row in rows)
                if not keep_marker:
                    for row in rows:
                        del row["ofx_utc_dates"]
                data = json.dumps(rows).encode()
            target.writestr(item, data)

    restored = await client.post(
        "/api/backups/restore-upload",
        files={"file": ("backup.zip", edited.getvalue(), "application/zip")},
        data={"content": "both", "mode": "new_workspace"},
        headers=auth_headers,
    )
    assert restored.status_code == 200, restored.text
    workspace_id = uuid.UUID(restored.json()["workspace_id"])
    marker = await session.scalar(
        select(ImportLog.ofx_utc_dates).where(ImportLog.workspace_id == workspace_id)
    )
    assert marker is (not keep_marker)
