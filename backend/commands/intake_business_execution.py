"""已确认业务的写入编排，由收件命令调用，事务由外层统一管理。"""
from datetime import datetime
from sqlalchemy.orm import Session
from events import emit
from crud.base import log_op
from errors import BusinessError, ErrorCode
import models
from commands.base import dispatch
from commands.orders import CreateInvoice, CreateInvoiceWithFixedAsset
from commands.personal_advance_commands import CreatePersonalAdvance
from commands.cash_commands import CreatePayment, CreateReceipt, CreateExpense
from schemas.expense import ExpenseCreate
from schemas.payment import PaymentCreate
from schemas.receipt import ReceiptCreate
from schemas.personal_advance import PersonalAdvanceCreate
from domain.line_tax import resolve_line_tax
from services.intake_business import (booking_facts, intake_tax_rate, validate_business,
                                      last_move_id, voucher_summary)
from services.payable_status import recalculate_payment_status
from services.receivable_status import recalculate_sale_order_status
from utils import Q2
from utils.price import MONEY_QUANT, line_amount_from, zero_if_absent, ROUND_HALF_UP
from account_codes import ACCOUNTS_PAYABLE
from operation_result import EntityType

def run_business(db: Session, account_id: int, operator: str, intake: models.InvoiceIntake,
                 facts: dict, *, preview: bool = False) -> dict:
    """使用用户确认事实派发业务及结算命令，预演也走同一条路径。"""
    f = validate_business(db, account_id, intake, facts)
    confirmed = booking_facts(facts, f)
    before_move = last_move_id(db, account_id)
    common_invoice = dict(account_id=account_id, operator=operator,
        invoice_no=intake.invoice_no, direction=intake.direction, invoice_type=intake.invoice_type,
        tax_rate=intake_tax_rate(intake, f),
        tax_amount=intake.tax_amount, amount_with_tax=intake.amount_with_tax,
        counterparty_name=intake.counterparty_name, seller_name=intake.seller_name or '',
        buyer_name=intake.buyer_name or '', pdf_path=intake.file_path)
    if f.business_kind == EntityType.EXPENSE.value:
        # 单据侧付款方式恒 company：系统既定口径是"个人垫付必须显式传 private_advance"，
        # 收件确认的垫付结算是 settlement 维度事实（见下方 CreatePersonalAdvance 分支），
        # 不以改写单据付款方式表达。
        created = dispatch(CreateExpense(account_id=account_id, operator=operator,
            expense=ExpenseCreate(category=f.expense_category,
                # validate_business 已对费用类业务把 functional_category 列为必需事实，
                # 缺值在入口就报 INTAKE_FACTS_INCOMPLETE，这里不替它兜底
                functional_category=f.functional_category,
                amount=f.amount_with_tax, expense_date=datetime.combine(f.actual_date, datetime.min.time()),
                payment_method='company', payment_status='unpaid',
                description=f.description or f'资料收件#{intake.id}')), db)
        order, kind, invoice = db.get(models.Expense, created['entity_id']), EntityType.EXPENSE.value, None
        if f.has_invoice:
            # 同上：费用票的垫付结算由 settlement 分支独立承载，票面按公司账套口径记账
            invoice = dispatch(CreateInvoice(**common_invoice, amount_without_tax=intake.amount_without_tax,
                issue_date=intake.issue_date.date(), related_order_type=kind, related_order_id=order.id,
                certification_status='pending' if intake.invoice_type == 'special' else 'n_a', items=[], payment_method='company'), db)
    elif f.business_kind == EntityType.FIXED_ASSET.value:
        created = dispatch(CreateInvoiceWithFixedAsset(**common_invoice,
            issue_date=intake.issue_date.date().isoformat(), confirmed_business=confirmed,
            asset_code=f.asset_code, asset_name=f.asset_name, start_date=f.asset_start_date.isoformat(),
            useful_life=f.useful_life, salvage_rate=f.salvage_rate, items=[],
            # 固资建卡的方向/票种来自收件票面（common_invoice）；折旧方法与资产状态
            # 沿用建卡路径的既有取值，显式写在调用点
            asset_status='在用', depreciation_method='年限平均法'), db)
        invoice, order, kind = created[EntityType.INVOICE.value], created['asset'], EntityType.FIXED_ASSET.value
    else:
        # 明细单价为含税口径；行税额来自票面或用户录入，净额 = 行含税 − 行税额。
        # 多行含税票缺行税额时由事实校验拒绝；单行票用整票税额兜底。
        items = []
        for index, it in enumerate(f.items, start=1):
            line_gross = line_amount_from(it.quantity, it.unit_price)
            line_tax = resolve_line_tax(
                it.tax_amount,
                line_count=len(f.items),
                header_tax=f.tax_amount,
                line_index=index,
            )
            line_net = (line_gross - line_tax).quantize(Q2, rounding=ROUND_HALF_UP)
            if line_net < 0:
                raise BusinessError(
                    code=ErrorCode.INTAKE_LINE_TAX_CONFLICT,
                    data={'reason': f'第 {index} 行税额大于行含税金额'},
                )
            unit_net = (line_net / it.quantity).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            items.append({
                'product_id': it.product_id,
                'quantity': it.quantity,
                'unit_price': str(unit_net),
                'tax_rate': str(it.tax_rate),
                'tax_amount': str(line_tax),
                'amount_with_tax': str(line_gross),
            })
        invoice = dispatch(CreateInvoice(**common_invoice,
        amount_without_tax=intake.amount_without_tax, issue_date=intake.issue_date.date(),
        business_date=f.actual_date, items=items,
        purchase_order_action='auto_create' if f.business_kind == 'purchase' else None,
        sale_order_action='auto_create' if f.business_kind == 'sale' else None, confirmed_business=confirmed,
        certification_status=('certified' if f.input_tax_deducted else 'pending') if f.business_kind == 'purchase' and intake.invoice_type == 'special' else 'n_a',
        # 采购/销售票同上：垫付结算是 settlement 维度事实（CreatePersonalAdvance），
        # 单据侧按公司账套口径 company 记账，个人垫付须显式传 private_advance 才改写
        certification_date=f.input_tax_deduction_date if f.business_kind == 'purchase' else None, payment_method='company'), db)
        kind = EntityType.PURCHASE_ORDER.value if f.business_kind == 'purchase' else EntityType.SALE_ORDER.value
        order = db.get(models.PurchaseOrder if f.business_kind == 'purchase' else models.SaleOrder, invoice.related_order_id)
    refs = {'invoice_id': invoice.id if invoice else None, 'business_type': kind, 'business_id': order.id}
    if f.settlement == 'personal':
        result = dispatch(CreatePersonalAdvance(account_id=account_id, operator=operator,
            settled_entity_type=kind, settled_entity_id=order.id,
            data=PersonalAdvanceCreate(advancer_name=f.advancer_name, amount=f.settlement_amount,
                advance_date=f.settlement_date, debit_account_code=ACCOUNTS_PAYABLE,
                description=f'资料收件#{intake.id}：代付供应商采购款')), db)
        refs['personal_advance_id'] = result['entity_id']
    elif f.settlement == 'company':
        # 本分支即"公司结算"路径（validate_business 已确认 settlement=company），
        # 收款方式/付款方式取 company 是该分支条件本身的派生，不是缺省猜测
        common = dict(amount=f.settlement_amount, bank_account_id=f.bank_account_id,
            description=f'资料收件#{intake.id}：已确认收付款',
            related_entity_type=kind, related_entity_id=order.id)
        when = datetime.combine(f.settlement_date, datetime.min.time())
        if f.business_kind == 'sale':
            result = dispatch(CreateReceipt(account_id=account_id, operator=operator,
                data=ReceiptCreate(receipt_type='sale', receipt_date=when, receipt_method='company',
                    **common)), db)
            refs['receipt_id'] = result['entity_id']
        else:
            # 公司结算只覆盖采购/费用票的付款：payment_type 恒非 salary，代扣个税
            # 事实在本路径不存在。Payment.withholding_tax_amount_l1 的 NULL 在会计上
            # 就是 0（A 类语义，登记在 utils.price.zero_if_absent），经该函数显式折 0。
            result = dispatch(CreatePayment(account_id=account_id, operator=operator,
                data=PaymentCreate(payment_type=EntityType.EXPENSE.value if kind == EntityType.EXPENSE.value else 'purchase',
                    payment_date=when, payment_method='company', withholding_tax_amount=zero_if_absent(None),
                    **common)), db)
            refs['payment_id'] = result['entity_id']
    if f.settlement != 'unpaid' and kind in (EntityType.PURCHASE_ORDER.value, EntityType.EXPENSE.value):
        snap = recalculate_payment_status(db, account_id, kind, order.id)
        order.payment_status = snap['status']
        db.flush()
        detail = f'资料收件#{intake.id}确认结算状态：{order.payment_status}'
        log_op(db, account_id, 'update', kind, order.id, detail, operator=operator)
    elif f.settlement != 'unpaid' and kind == EntityType.SALE_ORDER.value:
        # 状态一律按该单**累计净收款**派生（#179 唯一判据）。上面 company 分支的
        # CreateReceipt 已经在 cash_commands 里派生过一次，这里绝不能再拿
        # "本次结算额 vs 票面含税额"覆盖：分两期收款时第二笔收满也会被写回 partial，
        # 与同文件采购/费用分支（:110 用累计快照）自相矛盾。
        # personal + 销售这条不产生收款事实，派生结果就是 unpaid —— 这是真话；
        # 该组合本身是否该允许，另票处理，不在这里用状态字段替它圆场。
        recalculate_sale_order_status(db, account_id, order.id)
        db.flush()
        detail = f'资料收件#{intake.id}确认结算状态：{order.payment_status}'
        event = 'sale_order.fields_updated'
        emit(event, db=db, account_id=account_id, order=order, operator=operator, log_detail=detail)

    db.flush()
    # 采购引擎已生成库存流水，预演和实际执行读取同一结果。
    stock_moves = db.query(models.StockMove).filter_by(account_id=account_id,
        source_type=kind, source_id=order.id).order_by(models.StockMove.id).all()
    return {'is_preview': preview, 'business_date': f.actual_date.isoformat(),
        'invoice_date': intake.issue_date.date().isoformat() if invoice else None,
        'inventory_changes': [{'product_id': m.product_id, 'quantity': int(m.quantity_l1),
                               'value': str(m.total_cost_l2.quantize(Q2, rounding=ROUND_HALF_UP))} for m in stock_moves],
        'vouchers': voucher_summary(db, account_id, before_move, include_ids=not preview),
        **({} if preview else refs)}
