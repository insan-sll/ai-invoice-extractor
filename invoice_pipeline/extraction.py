"""Model-backed invoice extraction."""

from __future__ import annotations

import io
import re
from typing import Protocol

from pydantic import ValidationError
from pypdf import PdfReader

from invoice_pipeline.schemas import HeaderTotals, InvoiceData

EXTRACTION_PROMPT = (
    "Extract the invoice details, including every line item and every tax, fee, "
    "discount or surcharge listed between the subtotal and the amount due. "
    "Copy amounts exactly as printed."
)

MAX_PDF_BYTES = 20 * 1024 * 1024  # Gemini's limit for inline request data


# JSON-schema responses (response_mime_type + response_schema) are only available on the
# v1beta endpoint. Set it explicitly so a change in the SDK's default cannot break extraction.
GEMINI_API_VERSION = "v1beta"


class ExtractionError(RuntimeError):
    pass


class InvoiceExtractor(Protocol):
    def extract(self, pdf_bytes: bytes) -> InvoiceData: ...


class GeminiInvoiceExtractor:
    """Sends the PDF inline with the request.

    Inline data is not stored in Gemini's file service, so there is nothing to
    clean up afterwards and no copy of the invoice is left behind.
    """

    def __init__(self, api_key: str, model: str = "gemini-2.5-flash") -> None:
        from google import genai
        from google.genai import types

        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(api_version=GEMINI_API_VERSION),
        )
        self._model = model

    def extract(self, pdf_bytes: bytes) -> InvoiceData:
        from google.genai import types

        if len(pdf_bytes) > MAX_PDF_BYTES:
            raise ExtractionError("PDF is larger than the 20 MB request limit.")
        contents: list[types.PartUnionDict] = [
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            types.Part.from_text(text=EXTRACTION_PROMPT),
        ]
        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=InvoiceData,
                    temperature=0.0,
                ),
            )
        except Exception as exc:
            raise ExtractionError(f"Model request failed: {exc}") from exc

        if not response.text:
            raise ExtractionError("Model returned an empty response.")
        try:
            return InvoiceData.model_validate_json(response.text)
        except ValidationError as exc:
            raise ExtractionError("Model output did not match the invoice schema.") from exc


# ---- Deterministic printed-totals reader: no model, no API key -----------------------------
# Label rules for the printed page of German, English and French e-invoices. They are the
# rules of the FLUX benchmark (insan-sll/autonomous-contract-auditor,
# benchmarks/scripts/benchmark_zugferd.py), written against the ZUGFeRD corpus, so expect
# misses on other layouts.

_AMT = r"(-?\s?\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{1,4})|-?\d+(?:[.,]\d{1,4})?)"
_LABELS = {
    "invoice_id": [
        r"(?:Rechnung|Gutschrift|Rechnungskorrektur)\b[^\n]{0,45}?\bNr\.?\s*:?\s*(\S+)",
        r"Rechnungs(?:nummer|-Nr\.?)\s*:?\s*(\S+)",
        r"Invoice\s*(?:#|No\.?|Number)\s*:?\s*(\S+)",
        r"^Invoice\s+([A-Z0-9][\w/.-]+)$",
        r"^(?:Facture|Avoir)\s+(?:n°\s*)?(\S+)",
    ],
    "tax_basis_total": [
        r"Rechnungssumme ohne USt\.?\s*" + _AMT,
        r"Summe netto\s*" + _AMT,
        r"Net total:?\s*" + _AMT,
        r"Total HT\s*" + _AMT,
    ],
    "tax_total": [
        r"Steuerbetrag in(?: [A-Z]{3})?\s*" + _AMT,
        r"Summe USt\.?\s*" + _AMT,
        r"VAT total:?\s*" + _AMT,
        r"Total (?:taxes|TVA)\s*" + _AMT,
        r"Tax Total:?\s*" + _AMT,
    ],
    "grand_total": [
        r"Bruttosumme\s*" + _AMT,
        r"Rechnungsbetrag\s*" + _AMT,
        r"Total TTC\s*" + _AMT,
        r"(?:Invoice total|Gross total):?\s*" + _AMT,
        r"Due payable:?\s*" + _AMT,
        r"^Total\s+" + _AMT,
    ],
}
_CURRENCY = [
    (r"(?:Rechnungswährung|Currency|Devise)\s*:?\s*([A-Z]{3})", None),
    (r"€|\bEUR\b", "EUR"),
    (r"\bCHF\b", "CHF"),
    (r"\$|\bUSD\b", "USD"),
]


def _parse_amount(s: str) -> float:
    s = s.replace(" ", "").replace("\u00a0", "")
    negative = s.startswith("-")
    s = s.lstrip("-")
    # "1.234,56" (German) or "1,234.56" (English)
    s = s.replace(".", "").replace(",", ".") if re.search(r",\d{1,4}$", s) else s.replace(",", "")
    return -float(s) if negative else float(s)


def printed_text(pdf_bytes: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:  # pypdf raises several types for damaged files
        raise ExtractionError("The file is not a readable PDF.") from exc
    return text.replace("\u00a0", " ")  # some generators print labels with no-break spaces


def read_printed_totals(pdf_bytes: bytes) -> HeaderTotals:
    """Header fields from the printed page text only, ignoring any embedded XML."""
    text = printed_text(pdf_bytes)
    found: dict[str, str | float] = {}
    for field, patterns in _LABELS.items():
        for pattern in patterns:
            m = re.search(pattern, text, re.I | re.M)
            if m:
                value = m.group(1).strip()
                found[field] = value.rstrip(",;") if field == "invoice_id" else _parse_amount(value)
                break
    for pattern, fixed in _CURRENCY:
        m = re.search(pattern, text)
        if m:
            found["currency"] = fixed or m.group(1)
            break
    return HeaderTotals.model_validate(found)
