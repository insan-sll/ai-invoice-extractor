"""Model-backed invoice extraction."""

from __future__ import annotations

import io
import os
import re
import time
from collections.abc import Callable
from typing import Any, Protocol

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

# Gemini answers 429/5xx when it is overloaded ("503 UNAVAILABLE: high demand"). Those are
# retried after a pause, then sent once more to a lighter fallback model. Other errors are not.
TRANSIENT_CODES = {429, 500, 502, 503, 504}
RETRY_DELAYS_SECONDS = (3.0, 8.0)
DEFAULT_FALLBACK_MODEL = "gemini-2.5-flash-lite"


def generate_with_retries(
    generate: Callable[[str], str | None],
    model: str,
    fallback: str | None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str | None, str]:
    """Call generate(model), retrying overload errors; returns (text, model that answered)."""
    attempts: list[tuple[str, float | None]] = [(model, d) for d in (*RETRY_DELAYS_SECONDS, None)]
    if fallback and fallback != model:
        attempts.append((fallback, None))
    for i, (name, delay) in enumerate(attempts):
        try:
            return generate(name), name
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code not in TRANSIENT_CODES:
                raise ExtractionError(f"Model request failed: {exc}") from exc
            if i == len(attempts) - 1:
                status = getattr(exc, "status", "") or ""
                raise ExtractionError(
                    f"Gemini is overloaded right now ({code} {status}) and did not answer after "
                    f"{len(attempts)} tries. Wait a minute and try again."
                ) from exc
            if delay:
                sleep(delay)
    raise AssertionError("unreachable")


class ExtractionError(RuntimeError):
    pass


class InvoiceExtractor(Protocol):
    def extract(self, pdf_bytes: bytes) -> InvoiceData: ...


class GeminiInvoiceExtractor:
    """Sends the PDF inline with the request.

    Inline data is not stored in Gemini's file service, so there is nothing to
    clean up afterwards and no copy of the invoice is left behind.
    """

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-2.5-flash",
        fallback_model: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        from google import genai
        from google.genai import types

        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(api_version=GEMINI_API_VERSION),
        )
        self._model = model
        # Used only when the main model is overloaded; GEMINI_FALLBACK_MODEL="" disables it.
        self._fallback = fallback_model or (
            os.environ.get("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL) or None
        )
        self._sleep = sleep
        self.last_model: str | None = None  # the model that produced the last extraction

    def _generate(self, model: str, contents: Any) -> str | None:
        from google.genai import types

        response = self._client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=InvoiceData,
                temperature=0.0,
            ),
        )
        text: str | None = response.text
        return text

    def extract(self, pdf_bytes: bytes) -> InvoiceData:
        from google.genai import types

        if len(pdf_bytes) > MAX_PDF_BYTES:
            raise ExtractionError("PDF is larger than the 20 MB request limit.")
        contents: list[types.PartUnionDict] = [
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            types.Part.from_text(text=EXTRACTION_PROMPT),
        ]
        text, self.last_model = generate_with_retries(
            lambda m: self._generate(m, contents), self._model, self._fallback, self._sleep
        )
        if not text:
            raise ExtractionError("Model returned an empty response.")
        try:
            return InvoiceData.model_validate_json(text)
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
