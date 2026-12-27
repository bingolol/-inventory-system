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
            order_type="purchase", account_id=get_account_id(), operator="user",
            items=[], business_date=datetime(2026, 11, 1),
            auto_generated_from="INV-FIXTURE",
        deduct_inventory=True, has_invoice=True, payment_method='company', payment_status='unpaid'), db)

    assert caught.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert caught.value.data["field"] == "PurchaseOrder.inventory_account_code_l3"

    with pytest.raises(BusinessError) as invalid:
        dispatch(CreateOrder(
            order_type="purchase", account_id=get_account_id(), operator="user",
            items=[], business_date=datetime(2026, 11, 1),
            auto_generated_from="INV-FIXTURE", inventory_account_code="9999",
        deduct_inventory=True, has_invoice=True, payment_method='company', payment_status='unpaid'), db)
    assert invalid.value.code == ErrorCode.VALIDATION_ERROR


def test_invoice_update_rejects_invalid_related_order_type():
    """发票更新接口的关联单据类型也接同一 pattern，不能绕过校验。"""
    from schemas.invoice import InvoiceUpdate

    with pytest.raises(ValidationError):
        InvoiceUpdate(related_order_type="banana")


def test_surcharge_correction_saves_notes_without_amount_change(db):
    """金额不变只改备注/证据时，备注与证据必须落库。"""
    account_id = get_account_id()
    vat = VATDeclaration(
        account_id=account_id, period="2026-Q2", taxpayer_type="small_scale",
        total_revenue_l1=Decimal("0"), output_tax_l1=Decimal("0"),
        input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("0"),
        carry_forward_l1=Decimal("0"),
        period_start=date(2026, 4, 1), period_end=date(2026, 6, 30),
    verification_status='pending',
    )
    db.add(vat)
    db.flush()
    db.add(SurchargeDeclaration(
        account_id=account_id, period="2026-Q2", vat_declaration_id=vat.id,
        urban_construction_tax_l1=Decimal("7.00"), education_surcharge_l1=Decimal("3.00"),
        local_education_surcharge_l1=Decimal("2.00"), total_l1=Decimal("12.00"),
        declared_at=datetime(2026, 7, 7, 9, 0), source_evidence="",
        verification_status="pending", notes="旧备注", status="posted",
    ))
    db.commit()

    from commands.tax_declaration_commands import DeclareSurcharge
    dispatch(DeclareSurcharge(
        account_id=account_id, operator="user", period="2026-Q2",
        urban_construction_tax_l1=Decimal("7.00"), education_surcharge_l1=Decimal("3.00"),
        local_education_surcharge_l1=Decimal("2.00"),
        declared_at=datetime(2026, 7, 8, 9, 0), notes="补录申报回执",
    ), db)
    db.commit()

    row = db.query(SurchargeDeclaration).filter_by(
        account_id=account_id, period="2026-Q2").one()
    assert row.notes == "补录申报回执"
    assert row.verification_status == "verified"


def test_purchase_inventory_account_can_be_filled_before_completion(db):
    """历史未完成采购单可补齐存货科目；已完成单必须走冲红/取消。"""
    import models
    from commands.orders import UpdateOrderFields
    from enums import OrderStatus

    account_id = get_account_id()
    pending = models.PurchaseOrder(
        account_id=account_id, order_no="CG-FILL-PENDING-1",
        purchase_date_l1=datetime(2026, 11, 1), total_price_l1=Decimal("100.00"),
        status=OrderStatus.PENDING,
    order_type='retail',
    payment_method='company',
    payment_status='unpaid',
    )
    completed = models.PurchaseOrder(
        account_id=account_id, order_no="CG-FILL-DONE-1",
        purchase_date_l1=datetime(2026, 11, 1), total_price_l1=Decimal("100.00"),
        status=OrderStatus.COMPLETED,
    order_type='retail',
    payment_method='company',
    payment_status='unpaid',
    )
    db.add_all([pending, completed])
    db.commit()

    dispatch(UpdateOrderFields(
        order_type="purchase", account_id=account_id, operator="user",
        order_id=pending.id, inventory_account_code="1403",
    ), db)
    db.commit()
    db.refresh(pending)
    assert pending.inventory_account_code_l3 == "1403"

    with pytest.raises(BusinessError) as caught:
        dispatch(UpdateOrderFields(
            order_type="purchase", account_id=account_id, operator="user",
            order_id=completed.id, inventory_account_code="1403",
        ), db)
    assert caught.value.code == ErrorCode.ORDER_NOT_EDITABLE

    from commands.orders import RestoreOrder
    with pytest.raises(BusinessError) as restore:
        dispatch(RestoreOrder(
            order_type="purchase", account_id=account_id, operator="user",
            order_id=pending.id,
        ), db)
    assert restore.value.code == ErrorCode.ORDER_NOT_EDITABLE


def test_pending_purchase_completed_posts_journal_with_filled_account(db):
    """补齐存货科目后把未完成单置完成，必须真正入账且用补齐后的科目。"""
    import models
    import models_finance
    from commands.orders import UpdateOrderFields
    from enums import OrderStatus
    from factories import make_product

    account_id = get_account_id()
    product = make_product(db, account_id, purchase_price=Decimal("100"))
    order = models.PurchaseOrder(
        account_id=account_id, order_no="CG-FILL-POST-1",
        purchase_date_l1=datetime(2026, 11, 1), total_price_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("0"), status=OrderStatus.PENDING,
    order_type='retail',
    payment_method='company',
    payment_status='unpaid',
    )
    db.add(order)
    db.flush()
    db.add(models.PurchaseItem(
        order_id=order.id, product_id=product.id, quantity_l1=1,
        unit_price_l1=Decimal("100.00"), tax_rate_l1=Decimal("0"),
        total_price_l1=Decimal("100.00"),
    ))
    db.commit()

    dispatch(UpdateOrderFields(
        order_type="purchase", account_id=account_id, operator="user",
        order_id=order.id, inventory_account_code="1403", status=OrderStatus.COMPLETED,
    ), db)
    db.commit()

    move = db.query(models_finance.AccountMove).filter_by(
        source_type="purchase_order", source_id=order.id).one()
    rows = db.query(models_finance.LedgerAccount.code,
                    models_finance.AccountMoveLine.debit_l2).join(
        models_finance.AccountMoveLine,
        models_finance.AccountMoveLine.ledger_account_id == models_finance.LedgerAccount.id,
    ).filter(models_finance.AccountMoveLine.move_id == move.id).all()
    assert ("1403", Decimal("100.00")) in [
        (code, Decimal(str(debit))) for code, debit in rows]


def test_cancelled_purchase_restore_cannot_generate_entry(db):
    """完成入账后删除并冲红，恢复请求不能新增正向凭证。"""
    import models_finance
    from commands.orders import CancelOrder, CreateOrder, RestoreOrder
    from factories import make_product, make_supplier

    account_id = get_account_id()
    product = make_product(db, account_id, purchase_price=Decimal("100"))
    supplier = make_supplier(db, account_id)
    order = dispatch(CreateOrder(
        order_type="purchase", account_id=account_id, operator="user",
        supplier_id=supplier.id, business_date=datetime(2026, 11, 1),
        items=[{"product_id": product.id, "quantity_l1": 1,
                "unit_price_l1": Decimal("100.00"), "tax_rate_l1": Decimal("0")}],
        auto_generated_from="INV-TEST", inventory_account_code="1405",
    deduct_inventory=True, has_invoice=True, payment_method='company', payment_status='unpaid'), db)
    db.commit()

    def moves():
        return db.query(models_finance.AccountMove).filter_by(
            source_type="purchase_order", source_id=order.id
        ).order_by(models_finance.AccountMove.id).all()

    assert len([m for m in moves() if not m.is_reversal]) == 1

    dispatch(CancelOrder(
        order_type="purchase", account_id=account_id, operator="user", order_id=order.id,
    ), db)
    db.commit()
    assert any(m.is_reversal for m in moves())

    with pytest.raises(BusinessError) as caught:
        dispatch(RestoreOrder(
            order_type="purchase", account_id=account_id, operator="user", order_id=order.id,
        ), db)
    assert caught.value.code == ErrorCode.ORDER_NOT_EDITABLE
    db.rollback()

    positives = [m for m in moves() if not m.is_reversal]
    assert len(positives) == 1, [
        (m.id, m.is_reversal, m.state) for m in moves()]


def test_cancelled_unposted_purchase_cannot_be_activated(db):
    """从未入账的采购草稿删除后同样不能恢复。"""
    import models
    import models_finance
    from commands.orders import RestoreOrder
    from enums import OrderStatus
    from factories import make_product

    account_id = get_account_id()
    product = make_product(db, account_id, purchase_price=Decimal("100"))
    order = models.PurchaseOrder(
        account_id=account_id, order_no="CG-RESTORE-1",
        purchase_date_l1=datetime(2026, 11, 1), total_price_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("0"), status=OrderStatus.PENDING,
        inventory_account_code_l3="1405",
    order_type='retail',
    payment_method='company',
    payment_status='unpaid',
    )
    db.add(order)
    db.flush()
    db.add(models.PurchaseItem(
        order_id=order.id, product_id=product.id, quantity_l1=1,
        unit_price_l1=Decimal("100.00"), tax_rate_l1=Decimal("0"),
        total_price_l1=Decimal("100.00"),
    ))
    db.flush()
    order.status = OrderStatus.CANCELLED
    db.commit()

    with pytest.raises(BusinessError) as caught:
        dispatch(RestoreOrder(
            order_type="purchase", account_id=account_id, operator="user", order_id=order.id,
        ), db)
    assert caught.value.code == ErrorCode.ORDER_NOT_EDITABLE
    db.rollback()
    db.refresh(order)

    assert order.status == OrderStatus.CANCELLED
    assert db.query(models_finance.AccountMove).filter_by(
        source_type="purchase_order", source_id=order.id).count() == 0


def test_invoice_update_rejects_half_related_link(db):
    """关联类型与 ID 必须同时更新，不能只落半条关联。"""
    import models
    from commands.orders import UpdateInvoice

    account_id = get_account_id()
    invoice = models.Invoice(
        account_id=account_id, invoice_no="INV-HALF-LINK-1",
        direction="in", invoice_type="ordinary",
        amount_without_tax_l1=Decimal("100.00"), tax_amount_l1=Decimal("13.00"),
        amount_with_tax_l1=Decimal("113.00"),
        issue_date_l1=datetime(2026, 11, 1), counterparty_name="虚构供应商",
        seller_name="虚构供应商", buyer_name="本公司",
    certification_status_l3='n_a',
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    )
    db.add(invoice)
    db.commit()

    for half_link in ({"related_order_id": 123}, {"related_order_type": "purchase_order"}):
        with pytest.raises(BusinessError) as caught:
            dispatch(UpdateInvoice(
                account_id=account_id, operator="user", invoice_id=invoice.id,
                **half_link,
            ), db)
        assert caught.value.code == ErrorCode.VALIDATION_ERROR
        assert "必须同时提供" in caught.value.message


def test_invoice_update_rejects_nonexistent_related_order(db):
    """更新关联单据时校验目标存在且属于本账本，不能只靠 schema 值域。"""
    import models
    from commands.orders import UpdateInvoice

    account_id = get_account_id()
    invoice = models.Invoice(
        account_id=account_id, invoice_no="INV-LINK-UPDATE-1",
        direction="in", invoice_type="ordinary",
        amount_without_tax_l1=Decimal("100.00"), tax_amount_l1=Decimal("13.00"),
        amount_with_tax_l1=Decimal("113.00"),
        issue_date_l1=datetime(2026, 11, 1), counterparty_name="虚构供应商",
        seller_name="虚构供应商", buyer_name="本公司",
    certification_status_l3='n_a',
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    )
    db.add(invoice)
    db.commit()

    with pytest.raises(BusinessError) as caught:
        dispatch(UpdateInvoice(
            account_id=account_id, operator="user", invoice_id=invoice.id,
            related_order_type="purchase_order", related_order_id=999999,
        ), db)

    assert caught.value.code == ErrorCode.ORDER_NOT_FOUND


def test_invoice_link_order_types_match_enums():
    """关联校验集合与 schema pattern 共用 enums 真相源。"""
    from crud.invoice_linkage import VALID_ORDER_TYPES

    assert tuple(item.value for item in VALID_ORDER_TYPES) == INVOICE_LINK_ORDER_TYPE_VALUES




def test_private_advance_purchase_uses_2241_and_cannot_be_paid_again(client, db):
    """个人垫付采购的借方解析仍是 2241，但预演必须拒绝重复付款并引导偿还。"""
    import models
    from finance_integration import resolve_payment_debit_account
    from mcp_server import tools

    account_id = get_account_id()
    order = models.PurchaseOrder(
        account_id=account_id, order_no="CG2026—11-01-10:00-77",
        purchase_date_l1=datetime(2026, 11, 1), total_price_l1=Decimal("100.00"),
        payment_method="private_advance",
        order_type='retail',
        payment_status='unpaid',
    )
    db.add(order)
    db.flush()
    db.add(models.PersonalAdvance(
        account_id=account_id,
        advance_no=f"PA-2026-{order.id:04d}",
        advancer_name="测试垫付人",
        amount_l1=Decimal("100.00"),
        advance_date_l1=datetime(2026, 11, 1),
        debit_account_code="1405",
        settled_entity_type="purchase_order",
        settled_entity_id=order.id,
        description="个人垫付采购明细",
        repayment_status="unpaid",
        paid_amount_l4=Decimal("0"),
        is_reversed=False,
    ))
    db.commit()

    assert resolve_payment_debit_account("purchase", purchase_order=order) == "2241"
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": account_id, "instance_id": identity["instance_id"],
    })
    with pytest.raises(BusinessError) as caught:
        tools.create_payment({
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "purchase",
            "related_entity_type": "purchase_order",
            "related_entity_id": order.id,
            "amount": 10,
            "payment_date": "2026-11-01",
            "dry_run": True,
        })
    assert caught.value.code is ErrorCode.VALIDATION_ERROR
    assert "垫付明细偿还" in caught.value.ai_instruction
