"""Arithmetic checks on extracted invoices.

The model reads the numbers; this module checks that they agree with each
other. An invoice that does not reconcile is either misprinted or misread,
and in both cases it should go to a person before it reaches the ERP system.
"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from datetime import date

from pydantic import BaseModel
from pypdf import PdfReader

from invoice_pipeline.schemas import (
    FieldComparison,
    HeaderTotals,
    InvoiceData,
    XmlCrossCheck,
)

DEFAULT_TOLERANCE = 0.01


class ReconciliationIssue(BaseModel):
    check: str
    expected: float | None = None
    found: float | None = None
    message: str


def _differs(a: float, b: float, tolerance: float) -> bool:
    return abs(round(a - b, 2)) > tolerance


def reconcile(
    invoice: InvoiceData, tolerance: float = DEFAULT_TOLERANCE
) -> list[ReconciliationIssue]:
    issues: list[ReconciliationIssue] = []

    for index, item in enumerate(invoice.items, start=1):
        expected = round(item.quantity * item.unit_price, 2)
        if _differs(expected, item.total_amount, tolerance):
            issues.append(
                ReconciliationIssue(
                    check="line_total",
                    expected=expected,
                    found=item.total_amount,
                    message=(
                        f"Line {index} ({item.description}): {item.quantity} x "
                        f"{item.unit_price:,.2f} = {expected:,.2f}, "
                        f"but {item.total_amount:,.2f} is printed."
                    ),
                )
            )

    line_sum = round(sum(item.total_amount for item in invoice.items), 2)
    if invoice.subtotal is not None and _differs(line_sum, invoice.subtotal, tolerance):
        issues.append(
            ReconciliationIssue(
                check="subtotal",
                expected=line_sum,
                found=invoice.subtotal,
                message=(
                    f"Line items sum to {line_sum:,.2f}, "
                    f"but the subtotal is {invoice.subtotal:,.2f}."
                ),
            )
        )

    base = invoice.subtotal if invoice.subtotal is not None else line_sum
    expected_total = round(base + sum(a.amount for a in invoice.adjustments), 2)
    if _differs(expected_total, invoice.total_amount_due, tolerance):
        issues.append(
            ReconciliationIssue(
                check="total_due",
                expected=expected_total,
                found=invoice.total_amount_due,
                message=(
                    f"Subtotal plus adjustments is {expected_total:,.2f}, "
                    f"but the amount due is {invoice.total_amount_due:,.2f}."
                ),
            )
        )

    if invoice.invoice_date is not None:
        try:
            date.fromisoformat(invoice.invoice_date)
        except ValueError:
            issues.append(
                ReconciliationIssue(
                    check="invoice_date",
                    message=f"Invoice date {invoice.invoice_date!r} is not in YYYY-MM-DD format.",
                )
            )

    return issues


# ---- Embedded e-invoice XML as ground truth (ZUGFeRD / Factur-X) ---------------------------

XML_TOLERANCE = 0.02
CREDIT_NOTE = "381"  # CII credit notes store positive amounts; the print often shows them negative
_FIELDS = ("invoice_id", "currency", "tax_basis_total", "tax_total", "grand_total")


def embedded_xml(pdf_bytes: bytes) -> tuple[str, bytes] | None:
    """The first .xml attachment of a hybrid PDF, or None when the PDF carries none."""
    try:
        attachments = PdfReader(io.BytesIO(pdf_bytes)).attachments
    except Exception:  # pypdf raises several types for damaged files; treat as no XML
        return None
    for name, payloads in attachments.items():
        if name.lower().endswith(".xml") and payloads:
            return name, payloads[0]
    return None


def _find(el: ET.Element | None, path: str) -> ET.Element | None:
    if el is None:
        return None
    return el.find("/".join(f"{{*}}{p}" for p in path.split("/")))


def _amount(el: ET.Element | None) -> float | None:
    return float(el.text) if el is not None and el.text and el.text.strip() else None


def parse_cii(xml_bytes: bytes) -> tuple[HeaderTotals, str | None]:
    """Header totals and document type code from a Cross-Industry Invoice (ZUGFeRD 1 or 2)."""
    root = ET.fromstring(xml_bytes)
    doc = _find(root, "ExchangedDocument")
    if doc is None:
        doc = _find(root, "HeaderExchangedDocument")
    settle = root.find(".//{*}ApplicableHeaderTradeSettlement")
    if settle is None:
        settle = root.find(".//{*}ApplicableSupplyChainTradeSettlement")
    summ = _find(settle, "SpecifiedTradeSettlementHeaderMonetarySummation")
    if summ is None:
        summ = _find(settle, "SpecifiedTradeSettlementMonetarySummation")
    currency_el = _find(settle, "InvoiceCurrencyCode")
    currency = currency_el.text.strip() if currency_el is not None and currency_el.text else None
    taxes = summ.findall("{*}TaxTotalAmount") if summ is not None else []
    tax = next((t for t in taxes if t.get("currencyID") in (None, currency)), None)
    id_el = _find(doc, "ID")
    type_el = _find(doc, "TypeCode")
    return (
        HeaderTotals(
            invoice_id=id_el.text.strip() if id_el is not None and id_el.text else None,
            currency=currency,
            tax_basis_total=_amount(_find(summ, "TaxBasisTotalAmount")),
            tax_total=_amount(tax),
            grand_total=_amount(_find(summ, "GrandTotalAmount")),
        ),
        type_el.text.strip() if type_el is not None and type_el.text else None,
    )


def _consistent(t: HeaderTotals) -> bool | None:
    if t.tax_basis_total is None or t.tax_total is None or t.grand_total is None:
        return None
    return abs(t.tax_basis_total + t.tax_total - t.grand_total) <= XML_TOLERANCE


def _same(field: str, printed: object, xml: object, credit_note: bool) -> bool:
    if printed is None or xml is None:
        return False
    if field in ("invoice_id", "currency"):
        return str(printed).strip() == str(xml).strip()
    a, b = float(printed), float(xml)  # type: ignore[arg-type]
    if credit_note:
        a, b = abs(a), abs(b)
    return abs(a - b) <= 0.005


def cross_check(
    printed: HeaderTotals, xml_name: str, xml_bytes: bytes, compare: tuple[str, ...] = _FIELDS
) -> XmlCrossCheck:
    """Compare printed header fields with the embedded XML, field by field.

    The XML is the ground truth. A field the printed side did not provide is a mismatch,
    worded as missing rather than different.
    """
    xml, type_code = parse_cii(xml_bytes)
    credit = type_code == CREDIT_NOTE
    fields: list[FieldComparison] = []
    discrepancies: list[str] = []
    for f in compare:
        p, x = getattr(printed, f), getattr(xml, f)
        match = _same(f, p, x, credit)
        fields.append(
            FieldComparison(
                field=f,
                printed=None if p is None else str(p),
                xml=None if x is None else str(x),
                match=match,
            )
        )
        if not match and x is not None:
            label = f.replace("_", " ")
            discrepancies.append(
                f"{label}: not found on the printed page; the XML says {x}."
                if p is None
                else f"{label}: the printed page shows {p}, the embedded XML says {x}."
            )
    xml_ok = _consistent(xml)
    if xml_ok is False:
        discrepancies.append("The embedded XML's own totals do not add up (net + tax ≠ gross).")
    return XmlCrossCheck(
        xml_attachment=xml_name,
        type_code=type_code,
        xml=xml,
        printed=printed,
        fields=fields,
        xml_totals_consistent=bool(xml_ok),
        printed_totals_consistent=_consistent(printed),
        discrepancies=discrepancies,
    )


# A model extraction has no tax total or grand total (it has adjustments and an amount due,
# which are not the same figures), so only these three fields are compared for it.
MODEL_FIELDS = ("invoice_id", "currency", "tax_basis_total")


def header_totals(invoice: InvoiceData) -> HeaderTotals:
    """Printed header fields from a model extraction, for cross_check(..., MODEL_FIELDS)."""
    return HeaderTotals(
        invoice_id=invoice.invoice_number,
        currency=invoice.currency,
        tax_basis_total=invoice.subtotal,
    )
