from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from invoice_pipeline.extraction import read_printed_totals
from invoice_pipeline.pipeline import process_invoices
from invoice_pipeline.reconciliation import cross_check, embedded_xml, parse_cii
from invoice_pipeline.schemas import HeaderTotals, InvoiceData, LineItem

ROOT = Path(__file__).resolve().parent.parent
ZUGFERD = ROOT / "samples" / "zugferd"
EINFACH = ZUGFERD / "intarsys__zugferd_2p0_EN16931_Einfach.pdf"
MUSTANG = ZUGFERD / "Mustangproject__MustangGnuaccountingBeispielRE-20201121_508.pdf"
MISMATCH = ZUGFERD / "Mustangproject__MustangGnuaccountingBeispielRE-20201121_508_withBOM.pdf"
CORRECTION = ZUGFERD / "intarsys__zugferd_2p0_EN16931_Rechnungskorrektur.pdf"
APP = str(ROOT / "app.py")


def test_embedded_xml_is_found_and_parsed() -> None:
    attached = embedded_xml(EINFACH.read_bytes())
    assert attached is not None
    name, xml = attached
    totals, type_code = parse_cii(xml)

    assert name == "zugferd-invoice.xml"
    assert type_code == "380"
    assert totals == HeaderTotals(
        invoice_id="471102",
        currency="EUR",
        tax_basis_total=473.0,
        tax_total=56.87,
        grand_total=529.87,
    )


def test_plain_pdf_has_no_embedded_xml() -> None:
    assert embedded_xml((ROOT / "samples" / "invoice_aura_design.pdf").read_bytes()) is None
    assert embedded_xml(b"not a pdf") is None


@pytest.mark.parametrize("path", [EINFACH, MUSTANG, CORRECTION])
def test_printed_page_matches_the_xml(path: Path) -> None:
    pdf = path.read_bytes()
    attached = embedded_xml(pdf)
    assert attached is not None
    check = cross_check(read_printed_totals(pdf), *attached)

    assert all(f.match for f in check.fields), check.discrepancies
    assert check.agrees
    assert check.xml_totals_consistent
    assert check.printed_totals_consistent


def test_mustang_507_vs_508_mismatch_is_flagged() -> None:
    pdf = MISMATCH.read_bytes()
    attached = embedded_xml(pdf)
    assert attached is not None
    check = cross_check(read_printed_totals(pdf), *attached)

    invoice_id = next(f for f in check.fields if f.field == "invoice_id")
    assert invoice_id.printed == "RE-20190610/507"
    assert invoice_id.xml == "RE-20201121/508"
    assert not invoice_id.match
    assert not check.agrees
    assert check.discrepancies == [
        "invoice id: the printed page shows RE-20190610/507, the embedded XML says RE-20201121/508."
    ]
    # Every amount still agrees: only the number differs.
    assert all(f.match for f in check.fields if f.field != "invoice_id")


def test_correction_invoice_keeps_its_negative_totals() -> None:
    printed = read_printed_totals(CORRECTION.read_bytes())
    assert (printed.tax_basis_total, printed.tax_total, printed.grand_total) == (
        -7.67,
        -1.12,
        -8.79,
    )


def test_credit_note_sign_convention() -> None:
    xml = b"""<rsm:CrossIndustryInvoice
      xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
      xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100">
      <rsm:ExchangedDocument><ram:ID>CN-1</ram:ID><ram:TypeCode>381</ram:TypeCode></rsm:ExchangedDocument>
      <rsm:SupplyChainTradeTransaction><ram:ApplicableHeaderTradeSettlement>
        <ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
        <ram:SpecifiedTradeSettlementHeaderMonetarySummation>
          <ram:TaxBasisTotalAmount>100.00</ram:TaxBasisTotalAmount>
          <ram:TaxTotalAmount currencyID="EUR">19.00</ram:TaxTotalAmount>
          <ram:GrandTotalAmount>119.00</ram:GrandTotalAmount>
        </ram:SpecifiedTradeSettlementHeaderMonetarySummation>
      </ram:ApplicableHeaderTradeSettlement></rsm:SupplyChainTradeTransaction>
    </rsm:CrossIndustryInvoice>"""
    printed = HeaderTotals(
        invoice_id="CN-1", currency="EUR", tax_basis_total=-100, tax_total=-19, grand_total=-119
    )
    check = cross_check(printed, "factur-x.xml", xml)

    assert check.type_code == "381"
    assert check.agrees  # a credit note printed negative matches its positive XML amounts


def test_missing_printed_field_is_reported_as_missing() -> None:
    attached = embedded_xml(EINFACH.read_bytes())
    assert attached is not None
    check = cross_check(HeaderTotals(invoice_id="471102", currency="EUR"), *attached)

    assert (
        "tax basis total: not found on the printed page; the XML says 473.0." in check.discrepancies
    )
    assert check.printed_totals_consistent is None


class EinfachExtractor:
    def extract(self, pdf_bytes: bytes) -> InvoiceData:
        return InvoiceData(
            vendor_name="Lieferant GmbH",
            invoice_number="471102",
            currency="EUR",
            items=[
                LineItem(description="Trennblätter", quantity=20, unit_price=9.9, total_amount=198),
                LineItem(
                    description="Joghurt Banane", quantity=50, unit_price=5.5, total_amount=275
                ),
            ],
            subtotal=473.0,
            total_amount_due=529.87,
        )


def test_pipeline_attaches_the_xml_check() -> None:
    (result,) = process_invoices([("einfach.pdf", EINFACH.read_bytes())], EinfachExtractor())

    assert result.xml_check is not None
    assert result.xml_check.discrepancies == []
    assert [f.field for f in result.xml_check.fields] == [
        "invoice_id",
        "currency",
        "tax_basis_total",
    ]


def test_app_presets_run_without_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    at = AppTest.from_file(APP, default_timeout=30).run()

    preset = at.selectbox(key="zugferd_preset")
    assert preset.value.startswith("Einfach")
    at.button(key="zugferd_check").click().run()
    assert not at.exception
    assert "agree on all five fields" in at.success[0].value

    mismatch = next(o for o in preset.options if o.startswith("Mismatch Edge Case"))
    at.selectbox(key="zugferd_preset").set_value(mismatch).run()
    at.button(key="zugferd_check").click().run()
    assert any("RE-20190610/507" in w.value and "RE-20201121/508" in w.value for w in at.warning)
    # The model section below still asks for its key.
    assert "GEMINI_API_KEY is not set" in at.error[0].value
