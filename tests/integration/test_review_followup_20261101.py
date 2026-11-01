"""2026-11-01 复审修复回归：订正预填的数据源、MCP 付款提示科目、待核状态口径。"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from commands.base import dispatch
from commands.orders import CreateOrder
from enums import INVOICE_LINK_ORDER_TYPE_VALUES
from errors import BusinessError, ErrorCode
from helpers import get_account_id
from models_finance import SurchargeDeclaration, VATDeclaration
from routers.tax_declaration import list_declarations


def test_declaration_list_returns_evidence_for_correction_prefill(db):
    """订正弹窗预填依赖列表返回证据；待核标记依赖 verification_status 而不是日期有无。"""
    account_id = get_account_id()
    vat = VATDeclaration(
        account_id=account_id, period="2026-Q1", taxpayer_type="small_scale",
        total_revenue_l1=Decimal("0"), output_tax_l1=Decimal("0"),
        input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("0"),
        declared_vat_l1=Decimal("71.28"), declared_at=datetime(2026, 4, 7, 9, 0),
        source_evidence="电子税务局申报查询页", verification_status="verified",
        carry_forward_l1=Decimal("0"),
        period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
    )
    db.add(vat)
    db.flush()
    db.add(SurchargeDeclaration(
        account_id=account_id, period="2026-Q1", vat_declaration_id=vat.id,
        urban_construction_tax_l1=Decimal("7.00"), education_surcharge_l1=Decimal("3.00"),
        local_education_surcharge_l1=Decimal("2.00"), total_l1=Decimal("12.00"),
        # 存量记录：declared_at 有值（旧语义=录入时间），但证据未核实 → 仍须标待核
        declared_at=datetime(2026, 4, 7, 9, 0), source_evidence="",
        verification_status="pending", status="posted",
    ))
    db.commit()

    rows = list_declarations(account_id=account_id, db=db)

    assert rows[0]["vat_source_evidence"] == "电子税务局申报查询页"
    assert rows[0]["vat_declared_at"] == "2026-04-07T09:00:00"
    assert rows[0]["surcharge_source_evidence"] == ""
    assert rows[0]["surcharge_verification_status"] == "pending"
    assert rows[0]["surcharge_notes"] == ""


def test_create_purchase_order_requires_inventory_account(db):
    """采购建单缺库存科目时显式拒绝，不再由凭证层猜 1405。"""
    with pytest.raises(BusinessError) as caught:
        dispatch(CreateOrder(
            order_type="purchase", account_id=get_account_id(), operator="test",
            items=[], business_date=datetime(2026, 11, 1),
            auto_generated_from="INV-FIXTURE",
        ), db)

    assert caught.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert caught.value.data["field"] == "PurchaseOrder.inventory_account_code_l3"


def test_invoice_update_rejects_invalid_related_order_type():
    """发票更新接口的关联单据类型也接同一 pattern，不能绕过校验。"""
    from schemas.invoice import InvoiceUpdate

    with pytest.raises(ValidationError):
        InvoiceUpdate(related_order_type="banana")


def test_invoice_link_order_types_match_enums():
    """关联校验集合与 schema pattern 共用 enums 真相源。"""
    from crud.invoice_linkage import VALID_ORDER_TYPES

    assert tuple(item.value for item in VALID_ORDER_TYPES) == INVOICE_LINK_ORDER_TYPE_VALUES


def test_mcp_payment_hint_uses_other_payables_for_private_advance(client, db):
    """个人垫付采购的付款提示必须清 2241，不能只看 payment_type 说 2202。"""
    import models
    from mcp_server import tools

    account_id = get_account_id()
    order = models.PurchaseOrder(
        account_id=account_id, order_no="CG-TEST-PRIV-1",
        purchase_date_l1=datetime(2026, 11, 1), total_price_l1=Decimal("100.00"),
        payment_method="private_advance",
    )
    db.add(order)
    db.commit()

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": account_id, "instance_id": identity["instance_id"],
    })
    result = tools.create_payment({
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": order.id,
        "amount": 10,
        "payment_date": "2026-11-01",
        "dry_run": True,
    })

    assert "借:2241" in result["accounting_hint"], result["accounting_hint"]
