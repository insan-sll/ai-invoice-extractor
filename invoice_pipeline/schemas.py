"""Invoice data contract. Field descriptions are sent to the model as extraction instructions."""

from __future__ import annotations

from pydantic import BaseModel, Field


class LineItem(BaseModel):
    description: str = Field(description="Line item description as written on the invoice")
    quantity: float = Field(description="Quantity or hours billed")
    unit_price: float = Field(description="Price per unit or hourly rate")
    total_amount: float = Field(description="Amount charged for this line as printed")


class Adjustment(BaseModel):
    label: str = Field(description="Label as printed, e.g. 'State Tax (6.5%)' or 'Discount'")
    amount: float = Field(
        description="Signed amount: negative for discounts and credits, positive for taxes and fees"
    )


class InvoiceData(BaseModel):
    vendor_name: str = Field(description="Name of the company that issued the invoice")
    invoice_number: str | None = Field(default=None, description="Invoice number or ID")
    invoice_date: str | None = Field(
        default=None, description="Issue date in ISO 8601 format (YYYY-MM-DD)"
    )
    currency: str = Field(description="ISO 4217 currency code, e.g. USD or EUR")
    items: list[LineItem] = Field(description="Every billed line item")
    subtotal: float | None = Field(
        default=None, description="Subtotal before taxes, fees and discounts, if printed"
    )
    adjustments: list[Adjustment] = Field(
        default_factory=list,
        description="Every tax, fee, discount or surcharge between the subtotal and the total",
    )
    total_amount_due: float = Field(description="Final amount due as printed")


# ---- Printed totals vs embedded e-invoice XML (ZUGFeRD / Factur-X) -----------------------


class HeaderTotals(BaseModel):
    """Header fields as read from one source: the printed page or the embedded XML."""

    invoice_id: str | None = None
    currency: str | None = None
    tax_basis_total: float | None = None
    tax_total: float | None = None
    grand_total: float | None = None


class FieldComparison(BaseModel):
    field: str
    printed: str | None
    xml: str | None
    match: bool


class XmlCrossCheck(BaseModel):
    xml_attachment: str = Field(description="File name of the embedded XML")
    type_code: str | None = Field(default=None, description="UNTDID 1001 code, e.g. 380, 381, 384")
    xml: HeaderTotals
    printed: HeaderTotals
    fields: list[FieldComparison]
    xml_totals_consistent: bool = Field(description="XML: tax basis + tax = grand total (±0.02)")
    printed_totals_consistent: bool | None = Field(
        description="Printed: tax basis + tax = grand total (±0.02); None if a total is missing"
    )
    discrepancies: list[str] = Field(description="Printed-vs-XML differences, worded for a person")

    @property
    def agrees(self) -> bool:
        return not self.discrepancies and self.xml_totals_consistent
