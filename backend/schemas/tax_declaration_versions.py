"""Exact public historical declaration rows, without private request digests.

This route used FastAPI's raw dictionary JSON encoding, not the current
declaration DTOs. Preserve legacy nulls, numeric JSON amounts and ISO dates.
"""
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi.encoders import decimal_encoder
from pydantic import BaseModel, ConfigDict, PlainSerializer


JsonDecimal = Annotated[Decimal, PlainSerializer(decimal_encoder, return_type=int | float, when_used="json")]
JsonDate = Annotated[date, PlainSerializer(date.isoformat, return_type=str, when_used="json")]
JsonDateTime = Annotated[datetime, PlainSerializer(datetime.isoformat, return_type=str, when_used="json")]


class _DeclarationVersionOut(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: int
    account_id: int
    period: str
    is_current: bool
    supersedes_id: int | None
    revision_reason: str | None
    source_evidence: str | None
    declared_at: JsonDateTime | None
    created_at: JsonDateTime | None


class VATDeclarationVersionOut(_DeclarationVersionOut):
    taxpayer_type: str
    total_revenue_l1: JsonDecimal | None
    output_tax_l1: JsonDecimal | None
    output_tax_special_l1: JsonDecimal | None
    output_tax_semantics: str | None
    input_tax_l1: JsonDecimal | None
    vat_payable_l1: JsonDecimal | None
    declared_vat_l1: JsonDecimal | None
    carry_forward_l1: JsonDecimal | None
    period_start: JsonDate
    period_end: JsonDate
    form_version: str | None
    verification_status: str
    snapshot_at: JsonDateTime | None


class SurchargeDeclarationVersionOut(_DeclarationVersionOut):
    vat_declaration_id: int
    vat_payable_l1: JsonDecimal | None
    urban_construction_tax_l1: JsonDecimal | None
    education_surcharge_l1: JsonDecimal | None
    local_education_surcharge_l1: JsonDecimal | None
    total_l1: JsonDecimal | None
    verification_status: str
    notes: str | None
    status: str | None


class IncomeTaxDeclarationVersionOut(_DeclarationVersionOut):
    period_start: JsonDate
    period_end: JsonDate
    income_type: str
    operating_revenue_l1: JsonDecimal | None
    operating_cost_l1: JsonDecimal | None
    tax_and_surcharge_l1: JsonDecimal | None
    operating_expenses_l1: JsonDecimal | None
    actual_profit_l1: JsonDecimal | None
    tax_rate_l1: JsonDecimal | None
    tax_payable_l1: JsonDecimal | None
    reduction_amount_l1: JsonDecimal | None
    actual_tax_payable_l1: JsonDecimal | None
    cumulative_actual_tax_payable_l1: JsonDecimal | None
    declared_prepaid_cumulative_l1: JsonDecimal | None
    special_business_prepaid_l1: JsonDecimal | None
    tax_supplement_l1: JsonDecimal | None
    fact_source: str | None
    form_version: str | None
    notes: str | None
    snapshot_at: JsonDateTime | None


# The route selects exactly one ORM table for the requested tax type.
# No new discriminator is inserted into the already published JSON.
TaxDeclarationVersionListOut = (
    list[VATDeclarationVersionOut] | list[SurchargeDeclarationVersionOut] |
    list[IncomeTaxDeclarationVersionOut]
)
