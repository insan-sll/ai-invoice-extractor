"""Streamlit front end for the invoice pipeline."""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pandas as pd
import streamlit as st

from invoice_pipeline.extraction import ExtractionError, GeminiInvoiceExtractor, read_printed_totals
from invoice_pipeline.pipeline import (
    InvoiceResult,
    line_items_frame,
    process_invoices,
    to_csv_bytes,
)
from invoice_pipeline.reconciliation import cross_check, embedded_xml
from invoice_pipeline.schemas import XmlCrossCheck

st.set_page_config(page_title="Insan | Invoice Pipeline", layout="wide")
st.title("Invoice Data Pipeline")
st.write(
    "**1:** check real ZUGFeRD / Factur-X e-invoices in one click: the totals printed on the "
    "page are read with fixed rules and compared with the XML embedded in the same PDF, "
    "no API key needed. **2:** upload vendor invoices; a language model extracts the line "
    "items and plain Python checks that they add up."
)

# ---- 1. Printed page vs embedded XML: no model, no API key -----------------------------------

ZUGFERD_DIR = Path(__file__).resolve().parent / "samples" / "zugferd"
PRESETS = {
    "Einfach: simple German invoice (intarsys)": "intarsys__zugferd_2p0_EN16931_Einfach.pdf",
    "Rabatte: German invoice with allowances (intarsys)": (
        "intarsys__zugferd_2p0_EN16931_Rabatte.pdf"
    ),
    "RE-20201121/508: English invoice (Mustang project)": (
        "Mustangproject__MustangGnuaccountingBeispielRE-20201121_508.pdf"
    ),
    "Mismatch Edge Case: printed number differs from the XML (Mustang project)": (
        "Mustangproject__MustangGnuaccountingBeispielRE-20201121_508_withBOM.pdf"
    ),
    "Rechnungskorrektur: correction with negative totals (intarsys)": (
        "intarsys__zugferd_2p0_EN16931_Rechnungskorrektur.pdf"
    ),
}

st.header("1. Real ZUGFeRD E-Invoice Presets")
st.caption(
    "Official test invoices from the ZUGFeRD/corpus project (Apache 2.0), "
    "github.com/ZUGFeRD/corpus. Each PDF carries the invoice twice: printed, and as "
    "embedded XML, which serves as the ground truth."
)
pick_col, upload_col = st.columns([3, 2])
preset = pick_col.selectbox("Preset", list(PRESETS), key="zugferd_preset")
own = upload_col.file_uploader(
    "…or check your own e-invoice PDF", type=["pdf"], key="zugferd_upload"
)

if st.button("Check printed page against embedded XML", key="zugferd_check"):
    st.session_state.pop("zugferd_result", None)
    name, pdf = (
        (own.name, own.getvalue())
        if own is not None
        else (PRESETS[preset], (ZUGFERD_DIR / PRESETS[preset]).read_bytes())
    )
    attached = embedded_xml(pdf)
    if attached is None:
        st.warning(
            f"{name} has no embedded ZUGFeRD / Factur-X XML, so there is nothing to compare."
        )
    else:
        try:
            st.session_state["zugferd_result"] = (
                name,
                cross_check(read_printed_totals(pdf), *attached),
            )
        except (ExtractionError, ET.ParseError) as exc:
            st.warning(f"Could not read {name}: {exc}")

zugferd: tuple[str, XmlCrossCheck] | None = st.session_state.get("zugferd_result")
if zugferd is not None:
    name, check = zugferd
    st.markdown(f"**{name}** · embedded `{check.xml_attachment}` · type code {check.type_code}")
    if check.agrees:
        st.success("Printed page and embedded XML agree on all five fields; totals add up.")
    else:
        st.warning(
            "Printed page and embedded XML disagree:\n\n"
            + "\n".join(f"- {d}" for d in check.discrepancies)
        )
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Field": f.field,
                    "Printed page": f.printed,
                    "Embedded XML": f.xml,
                    "Match": "yes" if f.match else "NO",
                }
                for f in check.fields
            ]
        ),
        hide_index=True,
    )
    yes_no = {True: "yes", False: "no", None: "not checked"}
    st.caption(
        f"Net + tax = gross (±0.02): XML {yes_no[check.xml_totals_consistent]}, "
        f"printed {yes_no[check.printed_totals_consistent]}. Rule-based, no language model."
    )

st.divider()

# ---- 2. Model extraction + arithmetic checks: needs a Gemini API key ---------------------

st.header("2. Extract vendor invoices with the language model")
st.write(
    "Upload vendor invoices as PDF. Each one is extracted into structured line items "
    "and checked for arithmetic consistency before export."
)

api_key = os.environ.get("GEMINI_API_KEY")
if not api_key:
    st.error("GEMINI_API_KEY is not set. Add it to the environment or to Streamlit secrets.")
    st.stop()

model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
interval = float(os.environ.get("REQUEST_INTERVAL_SECONDS", "4"))


@st.cache_resource
def get_extractor(key: str, model_name: str) -> GeminiInvoiceExtractor:
    return GeminiInvoiceExtractor(api_key=key, model=model_name)


def render_result(result: InvoiceResult) -> None:
    st.markdown(f"#### {result.source_file}")
    if result.invoice is None:
        st.error(f"Extraction failed: {result.error}")
        return

    inv = result.invoice
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Vendor", inv.vendor_name)
    c2.metric("Invoice", inv.invoice_number or "not found")
    c3.metric("Amount due", f"{inv.total_amount_due:,.2f} {inv.currency}")
    c4.metric("Line items", len(inv.items))

    if result.reconciled:
        st.success("Reconciled: line items, subtotal, adjustments and total agree.")
    else:
        st.warning("Needs review:\n\n" + "\n".join(f"- {i.message}" for i in result.issues))

    if result.xml_check is not None:
        xc = result.xml_check
        if xc.discrepancies:
            st.warning(
                "Embedded e-invoice XML disagrees with the extraction:\n\n"
                + "\n".join(f"- {d}" for d in xc.discrepancies)
            )
        else:
            st.info(
                f"Embedded XML ({xc.xml_attachment}) confirms invoice number, currency "
                "and net total."
            )

    st.dataframe(pd.DataFrame([i.model_dump() for i in inv.items]), hide_index=True)
    if inv.adjustments:
        st.caption("Taxes, fees and discounts")
        st.dataframe(pd.DataFrame([a.model_dump() for a in inv.adjustments]), hide_index=True)


uploaded = st.file_uploader("Vendor invoices (PDF)", type=["pdf"], accept_multiple_files=True)

if uploaded and st.button("Process invoices", type="primary"):
    extractor = get_extractor(api_key, model)
    results: list[InvoiceResult] = []
    progress = st.progress(0.0, text="Starting...")

    files = ((f.name, f.getvalue()) for f in uploaded)
    models: set[str] = set()
    for done, result in enumerate(process_invoices(files, extractor, interval), start=1):
        results.append(result)
        used = extractor.last_model  # the main model, or the fallback when overloaded
        if result.ok and used:
            models.add(used)
        render_result(result)
        progress.progress(done / len(uploaded), text=f"Processed {done} of {len(uploaded)}")
    progress.empty()
    if models:
        st.caption(f"Extracted with {', '.join(sorted(models))}.")

    master = line_items_frame(results)
    st.divider()
    st.subheader("Combined line items")
    reconciled = sum(r.reconciled for r in results)
    st.write(
        f"{len(master)} line items from {sum(r.ok for r in results)} of {len(results)} invoices. "
        f"{reconciled} reconciled without issues."
    )
    if master.empty:
        st.error("No invoices were extracted successfully.")
    else:
        st.dataframe(master, hide_index=True)
        st.download_button(
            "Download combined CSV",
            data=to_csv_bytes(master),
            file_name="invoice_line_items.csv",
            mime="text/csv",
            type="primary",
        )
