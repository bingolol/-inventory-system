"""Actual HTTP/MCP declaration-version vocabulary, not a copied schema or payment tax domain."""
import asyncio

import pytest

from enums import DECLARATION_TAX_TYPE_VALUES, PaymentTaxType, KnowledgeTaxType
from errors import BusinessError, ErrorCode
from helpers import make_headers
from mcp_server import server, tools


def test_g33_http_enum_and_real_mcp_list_tools_declare_same_version_types(client):
    response = client.get("/api/enums")
    assert response.status_code == 200, response.text
    api_types = response.json()["values"]["declaration_tax_type"]
    listing = asyncio.run(server.list_tools())
    tool = next(item for item in listing if item.name == "get_tax_declaration_versions")
    schema_types = tool.inputSchema["properties"]["tax_type"]["enum"]
    assert schema_types == api_types == list(DECLARATION_TAX_TYPE_VALUES)
    assert schema_types == [PaymentTaxType.VAT, PaymentTaxType.SURCHARGE, PaymentTaxType.INCOME_TAX]
    assert PaymentTaxType.IIT not in schema_types
    assert KnowledgeTaxType.CIT not in schema_types


@pytest.mark.parametrize("tax_type", [PaymentTaxType.IIT, KnowledgeTaxType.CIT, "unknown"])
def test_g33_declaration_history_rejects_non_declaration_tax_types(client, tax_type):
    h = make_headers(account_id=1)
    valid = client.get("/api/tax/declaration-versions", headers=h,
                       params={"tax_type": PaymentTaxType.VAT, "period": "2026-Q2"})
    assert valid.status_code == 200, valid.text
    assert isinstance(valid.json(), list)
    response = client.get("/api/tax/declaration-versions", headers=h,
                          params={"tax_type": tax_type, "period": "2026-Q2"})
    assert response.status_code == 422, response.text
    with pytest.raises(BusinessError) as raised:
        tools.get_tax_declaration_versions({"tax_type": tax_type, "period": "2026-Q2"})
    assert raised.value.code == ErrorCode.VALIDATION_ERROR
