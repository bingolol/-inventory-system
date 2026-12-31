"""Resolve purchase-return account and counterparty layout from actual original facts.

The return allocation engine remains responsible for amounts. No choice of inventory
account or liability account is inferred from today's balance, a default company
account, or arbitrary parameters to the journal template.
"""
from utils.price import ROUND_HALF_UP
from collections import defaultdict
from decimal import Decimal

from account_codes import (
    ACCOUNTS_PAYABLE, ADMINISTRATIVE_EXPENSES, INVENTORY_ACCOUNT_CODES,
    OTHER_PAYABLES, VAT_INPUT,
)
from errors import BusinessError, ErrorCode
from enums import PaymentMethod
from lineage import reads
from models import Invoice, Product, PurchaseOrder, ReturnAllocation, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, PurchaseReturn
from operation_result import EntityType
from utils import Q2


def _invalid(details):
    return BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={
        "field": "purchase_return_source", "field_label": "采购退货原单及实际原凭证科目", "details": details,
    }, ai_instruction="STOP_RETRYING. 核对实际原采购、原凭证、退货来源和垫付/退款情况；不猜科目或另记资金。")


@reads(PurchaseOrder.inventory_account_code_l3)
def resolve_original_purchase_accounts(db, account_id, order_id, *, as_of=None):
    """One authority for actual original purchase account and counterparty identity.

    Shared source identities may be consumed by precommit checks and the independent
    auditor; no expected or actual return amount is calculated here.
    """
    from finance_integration import get_existing_ledger_id
    from policy.business_date import as_business_date
    order = db.query(PurchaseOrder).filter_by(account_id=account_id, id=order_id).one_or_none()
    ledger = get_existing_ledger_id(db, account_id)
    if order is None or ledger is None or order.inventory_account_code_l3 not in INVENTORY_ACCOUNT_CODES:
        raise _invalid("原采购归属或已确认存货用途不明")
    cutoff=as_business_date(as_of) if as_of is not None else None
    query=db.query(AccountMove).filter_by(ledger_id=ledger,source_type=EntityType.PURCHASE_ORDER.value,
                                         source_id=order.id,state="posted")
    if cutoff is not None:query=query.filter(AccountMove.date_l1<=cutoff)
    posted=query.all()
    originals=[m for m in posted if not m.is_reversal]
    ids={m.id for m in originals}
    if any(m.is_reversal and (m.reversed_entry_id is None or m.reversed_entry_id not in ids) for m in posted):
        raise _invalid("原采购反向凭证指向未知原凭证")
    if ids:
        reversals=db.query(AccountMove).filter(AccountMove.is_reversal==True,AccountMove.state=="posted",
                                             AccountMove.reversed_entry_id.in_(ids))
        if cutoff is not None:reversals=reversals.filter(AccountMove.date_l1<=cutoff)
        grouped=defaultdict(list)
        for reversal in reversals:
            if reversal.ledger_id!=ledger or reversal.date_l1 is None:
                raise _invalid("原凭证反向归属与期间无法核对")
            grouped[reversal.reversed_entry_id].append(reversal)
        if any(len(rows)!=1 for rows in grouped.values()):
            raise _invalid("原采购存在重复冲红凭证")
        originals=[m for m in originals if m.id not in grouped]
    if len(originals) != 1 or originals[0].move_type != EntityType.PURCHASE_ORDER.value:
        raise _invalid("原采购当前有效原凭证非唯一")
    move = originals[0]
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id
    ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger).all()
    credits = [(line, account.code) for line, account in lines if line.credit_l2 > 0]
    if len(lines) != len(move.line_ids) or len(credits) != 1 or credits[0][1] not in (ACCOUNTS_PAYABLE, OTHER_PAYABLES):
        raise _invalid("原采购贷方付款责任存在歧义或缺少当前账本权威凭证")
    liability, liability_code = credits[0]
    expected_liability = OTHER_PAYABLES if order.payment_method == PaymentMethod.PRIVATE_ADVANCE else (
        ACCOUNTS_PAYABLE if order.payment_method == PaymentMethod.COMPANY else None)
    if expected_liability != liability_code:
        raise _invalid("原采购付款方式与已过账原贷方不一致")
    if liability_code == ACCOUNTS_PAYABLE:
        if liability.partner_type != "supplier" or liability.partner_id != (order.supplier_id or 0):
            raise _invalid("原采购供应商与原凭证往来归属冲突")
    elif liability.partner_type != "advancer":
        raise _invalid("原个人垫付责任归属冲突")
    source_debits = {account.code:line.debit_l2 for line, account in lines if line.debit_l2 > 0}
    if len(source_debits) != sum(line.debit_l2 > 0 for line, _ in lines):
        raise _invalid("原采购借方科目分组存在歧义")
    return liability_code, liability.partner_id, liability.partner_type, source_debits


@reads(PurchaseOrder.inventory_account_code_l3)
@reads(Product.track_inventory_l3)
@reads(StockMove.quantity_l1)
def resolve_purchase_return_layout(db, source, expected_cost, tax_return, enable_vat_deduction):
    from finance_integration import get_existing_ledger_id
    from policy.business_date import as_business_date

    account_id, order_id = source.get("source_account_id"), source.get("original_purchase_id")
    if type(account_id) is not int or type(order_id) is not int:
        raise _invalid("缺少明确当前账本和原采购单")
    order = db.query(PurchaseOrder).filter_by(account_id=account_id, id=order_id).one_or_none()
    ledger = get_existing_ledger_id(db, account_id)
    if order is None or ledger is None or order.inventory_account_code_l3 not in INVENTORY_ACCOUNT_CODES:
        raise _invalid("原采购归属或已确认存货用途不明")
    kind, identity = source.get("source_model"), source.get("source_id")
    actual_day = as_business_date(source.get("date"))
    if kind == EntityType.PURCHASE_RETURN.value:
        document = db.query(PurchaseReturn).filter_by(id=identity, ledger_id=ledger,
                                                      original_order_id=order.id).one_or_none()
        if document is None or as_business_date(document.return_date_l1) != actual_day:
            raise _invalid("实际采购退货来源未关联本原采购")
    elif kind == EntityType.INVOICE.value:
        red = db.query(Invoice).filter_by(account_id=account_id, id=identity, direction="in",
                                            is_red_invoice=True).one_or_none()
        blue = db.query(Invoice).filter_by(account_id=account_id, id=red.related_original_invoice_id,
                direction="in", related_order_type="purchase_order", related_order_id=order.id).one_or_none() if red else None
        if blue is None or red.booked_date_l1 is None or as_business_date(red.booked_date_l1) != actual_day:
            raise _invalid("红票没有明确同账原蓝票及原采购关系")
    else:
        raise _invalid("采购退货来源类型未明确")

    from services.purchase_effective_basis import effective_purchase_basis
    effective=effective_purchase_basis(db,account_id,order,as_of=actual_day)
    liability_code,liability_partner_id,liability_partner_type,source_debits=(effective["liability"],effective["partner"],effective["partner_type"],effective["debits"])
    if tax_return > 0 and (not enable_vat_deduction or not effective["vat"]):
        raise _invalid("进项税额转出缺少已确认原进项税额来源")

    # ReturnAllocation.current_cost is a legacy named immutable calculation
    # field without _l2 suffix; it has a real source row, not a fake lineage ID.
    allocations = db.query(ReturnAllocation).filter_by(
        account_id=account_id, order_type="purchase_order", order_id=order.id,
        return_type=kind, return_id=identity,
    ).all()
    if (any(item.return_date != actual_day for item in allocations)
            or sum((item.current_cost for item in allocations), Decimal("0.00")).quantize(Q2, rounding=ROUND_HALF_UP) != expected_cost):
        raise _invalid("本次退货成本没有完整原单分摊事实")
    grouped = defaultdict(lambda: Decimal("0.00"))
    ordered_items = {item.product_id: item for item in order.items}
    for allocation in allocations:
        pid = allocation.product_id
        product = db.query(Product).filter_by(account_id=account_id, id=pid).one_or_none()
        if product is None or pid not in ordered_items or allocation.current_cost < 0:
            raise _invalid("本次退货分摊商品不属于原采购")
        stock = db.query(StockMove).filter_by(account_id=account_id, product_id=pid,
                                              source_type=EntityType.PURCHASE_ORDER.value, source_id=order.id).all()
        if product.track_inventory_l3:
            if len(stock) != 1 or stock[0].quantity_l1 <= 0:
                raise _invalid("原采购实际库存来源不明确，不按当前库存余额猜科目")
            code = order.inventory_account_code_l3
        else:
            if product.track_inventory_l3 is not False or stock:
                raise _invalid("原采购存货/服务分类存在冲突")
            code = ADMINISTRATIVE_EXPENSES
        if allocation.current_cost > 0 and code not in source_debits:
            raise _invalid("本次商品/服务分摊对应的原借方科目缺失")
        grouped[code] += allocation.current_cost
    if any(amount > source_debits.get(code, 0) for code, amount in grouped.items()):
        raise _invalid("本次分摊金额超原始已确认科目")
    return liability_code, liability_partner_id, liability_partner_type, dict(grouped)


def verify_posted_purchase_return_layout(db, move):
    """Read the actual posted source and verify its concrete account/partner effects.

    This is the structural JR guard; amount derivation remains with the original
    ReturnAllocation and journal tax calculation, not a second accounting engine.
    """
    if move.source_type == EntityType.PURCHASE_RETURN.value:
        doc = db.query(PurchaseReturn).filter_by(id=move.source_id, ledger_id=move.ledger_id).one_or_none()
        order_id = doc.original_order_id if doc else None
    elif move.source_type == EntityType.INVOICE.value:
        red = db.get(Invoice, move.source_id)
        blue = db.get(Invoice, red.related_original_invoice_id) if red else None
        order_id = blue.related_order_id if blue and blue.related_order_type=="purchase_order" else None
    else:
        order_id = None
    order = db.get(PurchaseOrder, order_id) if order_id is not None else None
    if order is None:
        raise _invalid("已过账退货凭证没有可核实原采购")
    allocations = db.query(ReturnAllocation).filter_by(account_id=order.account_id, order_type="purchase_order",
        order_id=order.id, return_type=move.source_type, return_id=move.source_id).all()
    cost = sum((a.current_cost for a in allocations), Decimal("0.00")).quantize(Q2, rounding=ROUND_HALF_UP)
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
            AccountMoveLine.move_id==move.id, LedgerAccount.ledger_id==move.ledger_id).all()
    if len(lines) != len(move.line_ids):
        raise _invalid("退货凭证分录所属账簿冲突")
    tax = sum((line.credit_l2 for line,a in lines if a.code==VAT_INPUT),Decimal("0.00"))
    liability, partner_id, partner_type, group = resolve_purchase_return_layout(db,{
        "source_account_id":order.account_id, "original_purchase_id":order.id,
        "source_model":move.source_type,"source_id":move.source_id,"date":move.date_l1,
    }, cost, tax, tax > 0)
    debits = [(a.code,line.partner_id,line.partner_type) for line,a in lines if line.debit_l2>0]
    credits = defaultdict(lambda: Decimal("0.00"))
    for line,account in lines:
        if line.credit_l2>0:
            credits[account.code] += line.credit_l2
    expected = {code:amount for code,amount in group.items() if amount>0}
    if tax>0:
        expected[VAT_INPUT]=tax
    if debits != [(liability,partner_id,partner_type)] or dict(credits)!=expected:
        raise _invalid("实际退货凭证科目/往来人与原采购来源不匹配")
