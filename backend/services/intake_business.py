"""已确认事实到既有业务命令的编排；不提交事务，不根据票面猜测交付或支付。"""
import hashlib
import json
from datetime import datetime
from decimal import Decimal
from sqlalchemy import func
import models
from models_finance import AccountMove, Ledger, LedgerAccount
from commands.base import dispatch
from commands.orders import CreateInvoice, CreateInvoiceWithFixedAsset
from commands.personal_advance_commands import CreatePersonalAdvance
from commands.cash_commands import CreatePayment, CreateReceipt, CreateExpense
from schemas.expense import ExpenseCreate
from schemas.payment import PaymentCreate
from schemas.receipt import ReceiptCreate
from schemas.personal_advance import PersonalAdvanceCreate
from schemas.intake_business import BusinessFacts, missing_fact_fields, FACT_LABELS
from commands.intake_commands import missing_posting_fields
from errors import BusinessError, ErrorCode
from utils import Q2


def invalid(message):
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR, message=message)


def validate_business(db, account_id, intake, facts):
    missing = missing_fact_fields(facts)
    if missing:
        invalid('业务事实尚未补全：' + '、'.join(FACT_LABELS[key] for key in missing))
    has_invoice = facts.get('business_kind') != 'expense' or facts.get('has_invoice')
    if has_invoice and missing_posting_fields(intake):
        invalid('请先保存并核对完整票面草稿')
    f = BusinessFacts.model_validate(facts)
    if not f.delivery_completed:
        invalid('交付或服务尚未完成，请保留草稿，实际完成后再确认入账')
    if f.business_kind == 'purchase' and (intake.direction != 'in' or f.purpose not in ('materials', 'resale')):
        invalid('采购须使用进项发票，并明确选择维修材料或转售商品')
    if f.business_kind == 'sale' and (intake.direction != 'out' or f.purpose not in ('resale', 'service')):
        invalid('销售须使用销项发票，并明确选择转售商品或服务')
    if f.business_kind == 'fixed_asset' and (intake.direction != 'in' or f.purpose != 'self_use'):
        invalid('固定资产须使用进项发票并确认自用用途')
    if has_invoice and (f.amount_with_tax != intake.amount_with_tax or f.tax_amount != intake.tax_amount):
        invalid('确认的业务金额与票面金额不一致，请先核对；不自动分摊差异')
    if f.tax_amount >= f.amount_with_tax:
        invalid('税额须小于价税合计')
    if f.business_kind in ('purchase', 'sale') and sum((it.unit_price * it.quantity).quantize(Q2) for it in f.items) != f.amount_with_tax - f.tax_amount:
        invalid('明细不含税金额合计与确认金额不一致')
    if f.business_kind != 'expense':
        partner_model = models.Customer if f.business_kind == 'sale' else models.Supplier
        partner = db.query(partner_model).filter_by(id=f.partner_id, account_id=account_id).first()
        if not partner or partner.name != intake.counterparty_name:
            invalid('交易方不属于当前账本或与票面交易方不一致，请核对选择')
    elif (f.purpose != 'expense' or f.input_tax_deducted or
          f.expense_category in ('工资', '税金及附加', '所得税') or
          (has_invoice and intake.direction != 'in') or (not has_invoice and f.tax_amount != 0)):
        invalid('费用用途、进项抵扣或税额需核对；工资、缴税及费用进项抵扣请走对应专用业务')
    for item in (f.items or []) if f.business_kind in ('purchase', 'sale') else []:
        product = db.query(models.Product).filter_by(id=item.product_id, account_id=account_id).first()
        if not product or product.track_inventory_l3 != (f.purpose != 'service'):
            invalid('请选择当前账本的产品，库存产品用于材料或商品，不管理库存的产品用于服务')
    account = db.get(models.Account, account_id)
    if f.business_kind in ('purchase', 'fixed_asset') and f.input_tax_deducted and (account.taxpayer_type_l3 != 'general' or intake.invoice_type != 'special'):
        invalid('当前纳税人类型或发票类型不支持已抵扣进项处理，请核对实际情况')
    if f.settlement != 'unpaid':
        if f.business_kind == 'sale' and f.settlement == 'personal':
            invalid('个人收取销售款涉及其他应收往来，请保留事实并单独核对，不能作为个人垫付款')
        if f.settlement_date < f.actual_date:
            invalid('付款早于交付，涉及预付款，请保留事实并单独核对预付业务')
        if f.settlement_amount > f.amount_with_tax:
            invalid('本次收付款不能超过该笔业务金额')
        if f.settlement == 'company' and not db.query(models.BankAccount).filter_by(
                id=f.bank_account_id, account_id=account_id).first():
            invalid('请明确选择当前账本的公司银行账户')
    return f


def fingerprint(db, account_id, intake, row):
    """预演后事实、票面、政策或库存/银行状态变化必须重新核对。"""
    data = {'revision': row.revision, 'facts': row.facts,
        'intake': {c.name: getattr(intake, c.name) for c in intake.__table__.columns
                   if c.name not in ('updated_at', 'created_at')}, 'dependencies': {}}
    for model in (models.Account, models.Product, models.Supplier, models.Customer, models.Inventory, models.BankAccount):
        query = db.query(model)
        query = query.filter(model.id == account_id) if model == models.Account else query.filter(model.account_id == account_id)
        data['dependencies'][model.__tablename__] = [
            {c.name: getattr(obj, c.name) for c in model.__table__.columns} for obj in query.order_by(model.id)]
    data['last_move'] = db.query(func.max(AccountMove.id)).scalar()
    return hashlib.sha256(json.dumps(data, default=str, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def voucher_summary(db, account_id, after_id=0, include_ids=False):
    account = db.get(models.Account, account_id)
    moves = db.query(AccountMove).join(Ledger, Ledger.id == AccountMove.ledger_id).filter(
        Ledger.code == account.code, AccountMove.id > after_id).order_by(AccountMove.id).all()
    result = []
    for move in moves:
        entry = {'date': move.date_l1.isoformat(), 'source_model': move.source_model,
            'lines': [{'account_code': db.get(LedgerAccount, line.ledger_account_id).code,
                       'debit': str(line.debit_l2.quantize(Q2)), 'credit': str(line.credit_l2.quantize(Q2))}
                      for line in move.line_ids]}
        if include_ids:
            entry.update(id=move.id, name=move.name, source_id=move.source_id)
        result.append(entry)
    return result


def run_business(db, account_id, operator, intake, facts, *, preview=False):
    f = validate_business(db, account_id, intake, facts)
    before_move = db.query(func.max(AccountMove.id)).scalar() or 0
    common_invoice = dict(account_id=account_id, operator=operator,
        invoice_no=intake.invoice_no, direction=intake.direction, invoice_type=intake.invoice_type,
        tax_rate=intake.tax_rate,
        tax_amount=intake.tax_amount, amount_with_tax=intake.amount_with_tax,
        counterparty_name=intake.counterparty_name, seller_name=intake.seller_name or '',
        buyer_name=intake.buyer_name or '', pdf_path=intake.file_path)
    if f.business_kind == 'expense':
        created = dispatch(CreateExpense(account_id=account_id, operator=operator,
            expense=ExpenseCreate(category=f.expense_category, functional_category=f.functional_category,
                amount=f.amount_with_tax, expense_date=datetime.combine(f.actual_date, datetime.min.time()),
                payment_method='company', description=f.description or f'资料收件#{intake.id}')), db)
        order, kind, invoice = db.get(models.Expense, created['entity_id']), 'expense', None
        if f.has_invoice:
            invoice = dispatch(CreateInvoice(**common_invoice, amount_without_tax=intake.amount_without_tax,
                issue_date=intake.issue_date.date(), related_order_type=kind, related_order_id=order.id,
                certification_status='pending' if intake.invoice_type == 'special' else 'n_a'), db)
    elif f.business_kind == 'fixed_asset':
        created = dispatch(CreateInvoiceWithFixedAsset(**common_invoice,
            issue_date=intake.issue_date.date().isoformat(), confirmed_business=facts,
            asset_code=f.asset_code, asset_name=f.asset_name, start_date=f.asset_start_date.isoformat(),
            useful_life=f.useful_life, salvage_rate=f.salvage_rate), db)
        invoice, order, kind = created['invoice'], created['asset'], 'fixed_asset'
    else:
        invoice = dispatch(CreateInvoice(**common_invoice,
        amount_without_tax=intake.amount_without_tax, issue_date=intake.issue_date.date(),
        business_date=f.actual_date, items=[it.model_dump() for it in f.items],
        purchase_order_action='auto_create' if f.business_kind == 'purchase' else None,
        sale_order_action='auto_create' if f.business_kind == 'sale' else None, confirmed_business=facts,
        certification_status=('certified' if f.input_tax_deducted else 'pending') if f.business_kind == 'purchase' and intake.invoice_type == 'special' else 'n_a',
        certification_date=f.input_tax_deduction_date if f.business_kind == 'purchase' else None), db)
        kind = 'purchase_order' if f.business_kind == 'purchase' else 'sale_order'
        order = db.get(models.PurchaseOrder if f.business_kind == 'purchase' else models.SaleOrder, invoice.related_order_id)
    refs = {'invoice_id': invoice.id if invoice else None, 'business_type': kind, 'business_id': order.id}
    if f.settlement == 'personal':
        result = dispatch(CreatePersonalAdvance(account_id=account_id, operator=operator,
            data=PersonalAdvanceCreate(advancer_name=f.advancer_name, amount=f.settlement_amount,
                advance_date=f.settlement_date, debit_account_code='2202',
                description=f'资料收件#{intake.id}：代付供应商采购款')), db)
        refs['personal_advance_id'] = result['entity_id']
    elif f.settlement == 'company':
        common = dict(amount=f.settlement_amount, bank_account_id=f.bank_account_id,
            description=f'资料收件#{intake.id}：已确认收付款',
            related_entity_type=kind, related_entity_id=order.id)
        when = datetime.combine(f.settlement_date, datetime.min.time())
        if f.business_kind == 'sale':
            result = dispatch(CreateReceipt(account_id=account_id, operator=operator,
                data=ReceiptCreate(receipt_type='sale', receipt_date=when, **common)), db)
            refs['receipt_id'] = result['entity_id']
        else:
            result = dispatch(CreatePayment(account_id=account_id, operator=operator,
                data=PaymentCreate(payment_type='expense' if kind == 'expense' else 'purchase', payment_date=when, **common)), db)
            refs['payment_id'] = result['entity_id']
    if f.settlement != 'unpaid' and hasattr(order, 'payment_status'):
        order.payment_status = 'paid' if f.settlement_amount == f.amount_with_tax else 'partial'
    db.flush()
    # 采购引擎已生成库存流水，预演和实际执行读取同一结果。
    stock_moves = db.query(models.StockMove).filter_by(account_id=account_id,
        source_type=kind, source_id=order.id).order_by(models.StockMove.id).all()
    return {'is_preview': preview, 'business_date': f.actual_date.isoformat(),
        'invoice_date': intake.issue_date.date().isoformat() if invoice else None,
        'inventory_changes': [{'product_id': m.product_id, 'quantity': int(m.quantity_l1),
                               'value': str(m.total_cost_l2.quantize(Q2))} for m in stock_moves],
        'vouchers': voucher_summary(db, account_id, before_move, include_ids=not preview),
        **({} if preview else refs)}
