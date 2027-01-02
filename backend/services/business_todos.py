"""从业务真相源只读生成待办；查询失败不能返回空清单。"""
from enums import InvoiceDirection, InvoiceType

from enums import PurchaseInvoiceDiscrepancyStatus
from services.tax_declaration_versions import active_version
import hashlib
import json
import logging
from datetime import date, datetime
from decimal import Decimal

import models
from models_todos import TodoDecision
from models_reporting import ReportVersion
from models_finance import (AccountMove, AccountMoveLine, LedgerAccount, VATDeclaration,
    SurchargeDeclaration, IncomeTaxDeclaration)
from models_bank import BankStatement, BankStatementLine, BankReconciliation, ReconciliationItem
from schemas.intake_business import missing_fact_fields, FACT_LABELS
from schemas.intake import missing_posting_fields
from services.report_versions import version_detail
from errors import BusinessError, ErrorCode
from utils import Q2
from utils.price import ROUND_HALF_UP
from utils.period import parse_period_bounds, period_bounds
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, OTHER_RECEIVABLES
from enums import IntakeStatus, OrderStatus, TODO_INTENT_ACTIONS
from operation_result import EntityType


def _task(key, kind, title, reason, route, source, period_start, period_end, tax_kind='none', status='pending_confirmation'):
    route = _validate_route(route)
    data = dict(key=key, kind=kind, title=title, reason=reason, route=route, source=source,
        period_start=str(period_start) if period_start is not None else None,
        period_end=str(period_end) if period_end is not None else None, tax_kind=tax_kind, base_status=status)
    data['fingerprint'] = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    return data


# 待办排序：已超期 → 临近期限 → 执行失败 → 其他；
# 同组按期限升序，无期限的排同组末尾；再按业务日期、编号稳定排序。
def _sort_key(task):
    deadline = task.get('deadline') or {}
    overdue = deadline.get('overdue')
    due_on = deadline.get('due_on')
    group = 0 if overdue is True else (1 if due_on else (2 if task['status'] == 'execution_failed' else 3))
    has_due = 0 if due_on else 1
    return (group, has_due, due_on or '', task.get('period_end') or '', task['key'])


# 待办 route 的 query 参数键白名单：键名是页面定位参数（API 表面，前端按名消费），
# 不是实体类型散写；值标注每个参数定位什么，新增键必须写明语义。
ROUTE_QUERY_KEYS = {
    'intake': '收件箱资料 id',
    'product': '商品 id',
    'asset': '固定资产 id',
    'period': '属期（YYYY-MM 或 YYYY-Qn）',
    'line': '银行流水行 id',
    'bank_account_id': '经当前账套授权的银行账户 id',
    'statement_id': '银行对账单原件 id',
    'item': '对账差异行 id',
    'invoice_no': '发票号码',
    'direction': '发票方向',
    'version': '报表版本 id',
    'tab': '页内标签页',
    'tax': '税种',
    'order': '销售/采购单 id',
}


def _validate_route(route: str) -> str:
    """route 只能是指向已存在页面的路径 + 白名单 query。

    死链会让用户点「去核对」被静默送回首页，所以这里在生成期就拒绝，
    而不是等前端兜底。
    """
    path, _, query = route.partition('?')
    if path not in ROUTE_PATHS:
        raise ValueError(f'待办 route 指向不存在的页面：{path}')
    for pair in filter(None, query.split('&')):
        key = pair.split('=', 1)[0]
        if key not in ROUTE_QUERY_KEYS:
            raise ValueError(f'待办 route 携带未登记的参数：{key}')
    return route


# 与 frontend/src/composables/menuConfig.js 的叶子 path 保持一致；
# 由 tests/unit/test_todo_routes_exist.py 双向比对，防止两边漂移。
ROUTE_PATHS = frozenset({
    '/intake', '/invoices', '/supply-chain', '/sales-customers', '/expense-outlay',
    '/funds/transactions', '/personal-advances', '/bank-accounts', '/bank-reconcile',
    '/inventory-goods', '/partners', '/finance/receivable/aging',
    '/financial-overview', '/financial-reports', '/cash-flows', '/finance/books',
    '/report-filling', '/period-end-tax', '/tax-payment-register', '/accounting-guide',
    '/fixed-assets', '/project-cost', '/', '/admin',
})


def _intakes(db, account_id, as_of):
    rows = db.query(models.InvoiceIntake, models.IntakeBusiness).outerjoin(models.IntakeBusiness,
        models.IntakeBusiness.intake_id == models.InvoiceIntake.id).filter(models.InvoiceIntake.account_id == account_id).all()
    tasks = []
    for intake, business in rows:
        if (business and business.status == 'executed') or intake.status in (IntakeStatus.POSTED, IntakeStatus.LINKED):
            continue
        facts = business.facts if business else {}
        from services.intake_business import input_tax_deductible
        missing = missing_fact_fields(facts, input_tax_deductible(db, account_id, intake, facts))
        face = (missing_posting_fields(intake, line_rates=bool(facts.get('items')))
                if facts.get('business_kind') != EntityType.EXPENSE.value or facts.get('has_invoice') else [])
        kind = 'missing_facts' if missing or face or facts.get('delivery_completed') is False else 'unposted'
        status = 'execution_failed' if business and business.status == 'failed' else (
            'executing' if business and business.status == 'executing' else
            'pending_confirmation' if kind == 'missing_facts' else 'pending_execution')
        reason = ('缺少：' + '、'.join([FACT_LABELS.get(key, key) for key in missing]) if missing else
            '票面尚待补齐' if face else '交付尚未完成，请核对实际日期' if facts.get('delivery_completed') is False else '事实已确认，尚未执行入账')
        source = {'intake_id': intake.id, 'filename': intake.original_filename, 'facts': facts,
            'revision': business.revision if business else 0, 'missing_fields': missing, 'missing_face': face,
            'last_error': business.last_error if business else None}
        actual = facts.get('actual_date')
        title = f'资料 #{intake.id} · {intake.original_filename}'
        if kind == 'unposted' and facts.get('settlement') == 'personal':
            # 个人垫付未入账单列一类，仍沿用资料键，避免同一资料重复催办。
            kind = 'unposted_advance'
            title = f'资料 #{intake.id} · 个人垫付未入账'
            reason = (f"{facts.get('advancer_name')} 于 {facts.get('settlement_date')} 垫付 "
                      f"{facts.get('settlement_amount')} 元，事实已确认但尚无垫付单和凭证；"
                      '执行入账后消除，不重复记公司付款')
            source = {**source, 'advancer_name': facts.get('advancer_name'),
                      'amount': facts.get('settlement_amount'), 'settlement_date': facts.get('settlement_date')}
        tasks.append(_task(f'intake:{intake.id}', kind, title, reason,
            f'/intake?intake={intake.id}', source, actual, actual, status=status))
    return tasks


def _suspicious_inventory(db, account_id, as_of):
    """按库存调整日志提示疑似测试来源；只提示核对，不删除、不冲销、不自行认定。"""
    from services.business_readiness import business_precheck
    tasks = []
    for issue in business_precheck(db, account_id, as_of):
        if issue['code'] != 'suspicious_source':
            continue
        source = issue.get('sources') or {}
        log_id = source.get('log_id')
        if log_id is None:
            continue
        business_source = source.get('business_source') or {}
        when = business_source.get('date')
        # 调整日志的 entity_id 即商品 id（product_commands 写入与 precheck 消费两侧同口径）；
        # 旧日志缺该值时只带 tab 落到库存页，不编造定位参数。
        product_id = source.get('product_id')
        route = '/inventory-goods?tab=inventory'
        if product_id is not None:
            route += f'&product={product_id}'
        tasks.append(_task(f'inventory-source:{log_id}', 'suspicious_inventory',
            f'库存来源待核实 · 调整日志 #{log_id}', issue['message'], route,
            {'amount': issue.get('amount'), **source}, when, when))
    return tasks


def _declared_unpaid(db, account_id, as_of):
    """已申报未缴由申报快照与归属缴款派生，不只靠缴款凭证反推。"""
    from crud.finance.tax_declarations import derive_tax_status
    declarations = []
    for row in db.query(VATDeclaration).filter(active_version(VATDeclaration), VATDeclaration.account_id == account_id,
            VATDeclaration.period_end <= as_of).all():
        declarations.append(('vat', '增值税', row.period, row.period_start, row.period_end, row.snapshot_at))
    for row in db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration), SurchargeDeclaration.account_id == account_id).all():
        start, end = parse_period_bounds(row.period)
        if end <= as_of:
            declarations.append(('surcharge', '附加税', row.period, start, end, row.declared_at))
    for row in db.query(IncomeTaxDeclaration).filter(active_version(IncomeTaxDeclaration), IncomeTaxDeclaration.account_id == account_id,
            IncomeTaxDeclaration.period_end <= as_of).all():
        declarations.append(('income_tax', '企业所得税', row.period, row.period_start, row.period_end, row.declared_at))
    tasks = []
    for tax_type, label, period, start, end, declared_at in declarations:
        status = derive_tax_status(db, account_id, tax_type, period)
        remaining = status['remaining_amount']
        if status['status'] != '已申报未缴' or remaining is None or remaining <= 0:
            continue
        tasks.append(_task(f'declaration:{tax_type}:{period.lower()}', 'declared_unpaid', f'{label} {period} · 已申报未缴',
            f"申报快照应缴 {status['declared_amount']} 元，已归属缴款 {status['paid_amount']} 元，尚差 {remaining} 元；"
            '按申报状态提示，不把截图或口头说明当作缴款',
            f'/period-end-tax?tab=paydiff&period={period}&tax={tax_type}',
            {'tax_type': tax_type, 'period': period, 'snapshot_id': status['snapshot_id'],
                'declared_amount': str(status['declared_amount']), 'paid_amount': str(status['paid_amount']),
                'remaining_amount': str(remaining), 'declared_at': declared_at.isoformat() if declared_at else None,
                'basis': '申报快照 + 归属缴款'}, start, end,
            'income_tax' if tax_type == 'income_tax' else 'vat', 'pending_execution'))
    return tasks


def _depreciation(db, account_id, as_of):
    from services.business_readiness import missing_depreciation
    tasks = []
    for row in missing_depreciation(db, account_id, as_of):
        start, _ = period_bounds(row['periods'][0])
        _, end = period_bounds(row['periods'][-1])
        tasks.append(_task(
            f"depreciation:{row['asset_id']}", 'missing_depreciation',
            row['asset_name'] + ' · 折旧待核对',
            '缺少折旧流水：' + '、'.join(row['periods']) + '；请在资产页审阅后计提，不自动重复入账',
            f"/fixed-assets?asset={row['asset_id']}&period={row['periods'][0]}",
            row, start, end, status='pending_execution'))
    return tasks


def _settlements(db, account_id, as_of):
    from services.general_ledger_identity import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    tasks = []
    for line, move in db.query(AccountMoveLine, AccountMove).join(AccountMove,
            AccountMoveLine.move_id == AccountMove.id).join(LedgerAccount,
            AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(AccountMove.ledger_id == ledger_id,
            AccountMove.state == 'posted', AccountMove.source_type.in_((EntityType.PAYMENT.value, EntityType.RECEIPT.value)),
            AccountMove.date_l1 <= as_of, AccountMoveLine.reconciled == False,
            AccountMoveLine.amount_residual_l2 > 0, LedgerAccount.code.in_((ACCOUNTS_RECEIVABLE, ACCOUNTS_PAYABLE, OTHER_RECEIVABLES))):
            # 2241 个人垫付不按往来核销跟踪，避免每笔垫付都报“未核销收付款”；
            # 偿还进度由个人垫付明细与按人欠款负责。
        tasks.append(_task(f'settlement:{line.id}', 'unreconciled', f'收付款凭证 {move.name} · 未核销',
            '正式往来分录仍有未核销余额，请核对原业务，不能重复收付', '/funds/transactions',
            {'move_id': move.id, 'line_id': line.id, 'entity_type': move.source_type, 'entity_id': move.source_id,
             'amount': str(line.amount_residual_l2)}, move.date_l1, move.date_l1))
    for row, statement in db.query(BankStatementLine, BankStatement).join(BankStatement).filter(BankStatement.account_id == account_id):
        if not row.matched_tx_ids and row.transaction_date_l1 <= as_of:
            # 流水行没有对账单期间字段，period 用交易日期自身的年月，是事实推导不是猜值。
            tasks.append(_task(f'bank-line:{row.id}', 'unreconciled', f'银行原始流水 #{row.id} · 待核对',
                '原始对账单尚未匹配账内流水',
                f"/bank-reconcile?period={row.transaction_date_l1.strftime('%Y-%m')}&bank_account_id={statement.bank_account_id}&statement_id={statement.id}&line={row.id}",
                {'statement_id': statement.id, 'bank_account_id': statement.bank_account_id, 'line_id': row.id,
                    'amount': str(row.amount_l1), 'description': row.description}, row.transaction_date_l1, row.transaction_date_l1))
    for row, rec in db.query(ReconciliationItem, BankReconciliation).join(BankReconciliation).filter(
            BankReconciliation.account_id == account_id, BankReconciliation.superseded_by_id.is_(None), ReconciliationItem.resolved == False):
        if rec.period <= as_of.strftime('%Y-%m'):
            tasks.append(_task(f'bank-difference:{row.id}', 'unreconciled', f'银行对账差异 #{row.id}',
                '对账差异尚未解决，需核对来源与处理依据',
                f'/bank-reconcile?period={rec.period}&bank_account_id={rec.bank_account_id}&item={row.id}'
                + (f'&statement_id={rec.statement_id}' if rec.statement_id is not None else ''),
                {'bank_account_id': rec.bank_account_id, 'statement_id': rec.statement_id,
                    'amount': str(row.amount_l2),
                    'type': row.item_type, 'notes': row.notes}, rec.period + '-01', rec.period + '-01'))
    return tasks


def _invoices(db, account_id, as_of):
    tasks = []
    for row in db.query(models.Invoice).filter_by(account_id=account_id, direction=InvoiceDirection.IN, invoice_type=InvoiceType.SPECIAL, is_reversed=False, is_red_invoice=False):
        if row.issue_date_l1.date() > as_of or row.certification_status_l3 == 'certified' or row.tax_amount_l1 <= 0:
            continue
        day = row.issue_date_l1.date()
        tasks.append(_task(f'certification:{row.id}', 'pending_certification', f'发票 {row.invoice_no} · 勾选待核实',
            '本地未登记已勾选；不证明税务平台未勾选，也不推定本期可抵扣',
            f'/invoices?invoice_no={row.invoice_no}&direction=in',
            {'invoice_id': row.id, 'tax_amount': str(row.tax_amount_l1), 'local_status': row.certification_status_l3,
             'issue_date': day.isoformat(), 'deduction_period': None}, None, None, 'vat'))
    return tasks


def _reports(db, account_id, as_of):
    tasks = []
    for version in db.query(ReportVersion).filter(ReportVersion.account_id == account_id, ReportVersion.period_end <= as_of.isoformat()):
        detail = version_detail(db, account_id, version.id)
        def add(suffix, kind, title, reason, source, tax_kind='none', status='pending_confirmation'):
            tasks.append(_task(f'report:{version.id}:{suffix}', kind, f'版本 #{version.id} · {title}', reason,
                f'/financial-reports?version={version.id}&tab=cwbb-xqykjzz', source, version.period_start, version.period_end, tax_kind, status))
        if detail['stale']:
            add('stale', 'historical_difference', '账本与快照已变化', '保留历史版本，请核对具体差异和新报表口径',
                {'differences': detail['differences'], 'current_sha256': detail['current_sha256']})
        for comparison in detail['history_comparisons']:
            differences = [row for row in comparison['rows'] if row['current_difference'] is None or Decimal(row['current_difference']) != 0]
            if differences:
                add(f"history:{comparison['evidence_id']}", 'historical_difference', '历史报送差异',
                    '逐行核对历史与当前口径，不以当期费用凑平', {'evidence_id': comparison['evidence_id'], 'rows': differences})
        for comparison in detail['metric_comparisons']:
            from services.report_metrics import metric_comparison
            from services.report_versions import current_report
            original = next(item for item in detail['evidence'] if item['id'] == comparison['evidence_id'])
            current = current_report(db, account_id, version.report_type, version.reference_date)
            live = metric_comparison(current, current, original['review'], detail['confirmed_income_tax_paid'])
            assets = [row for row in live['assets']['rows'] if row['difference'] is None or Decimal(row['difference']) != 0]
            taxes = [row for row in live['taxes'] if row['external_amount'] is not None and row['status'] != 'matched']
            missing = live['assets']['missing_quarters'] if live['assets']['rows'] else []
            if assets or taxes or missing:
                add(f"metrics:{comparison['evidence_id']}", 'historical_difference', '季度资产或所得税口径待核对',
                    '核对各季度首末资产、费用、预缴及实缴的独立来源；缺依据不能按零处理',
                    {'evidence_id': comparison['evidence_id'], 'assets': assets, 'taxes': taxes, 'missing_quarters': missing})
        has_export = any(item['kind'] == 'export_file' for item in detail['evidence'])
        for scope, field in (('financial_report', 'submission_status'), ('income_tax', 'income_tax_submission_status')):
            state = detail[field]
            if state != 'receipt_confirmed' and (state != 'no_evidence' or (scope == 'financial_report' and has_export)):
                add('receipt:' + scope, 'missing_receipt', '成功回执待核对', '本地文件或声明不能证明外部已成功受理',
                    {'submission_kind': scope, 'state': state}, 'income_tax' if scope == 'income_tax' else 'none',
                    'execution_failed' if state == 'receipt_failed' else 'pending_confirmation')
        # 同版本可能有多个历史核对，采用最新已核对资料，不累加重复应补数。
        reviewed = [item for item in detail['evidence'] if item['kind'] == 'historical_report' and item['review'] and item['review'].get('tax_metrics')]
        if reviewed:
            latest = max(reviewed, key=lambda item: item['review_id'])
            tax = latest['review']['tax_metrics']
            due = tax.get('due_current')
            if due is not None:
                due = Decimal(due) * (10000 if tax['unit'] == '万元' else 1)
                paid = Decimal(detail['confirmed_income_tax_paid'] or '0')
                if due > paid:
                    add('payment:income_tax', 'pending_payment', '所得税缴款待核对',
                        '已核对外部应补金额尚缺足额缴款证明；不自动冲减账面税款，也不认定税务机关未收款',
                        {'evidence_id': latest['id'], 'due': str(due.quantize(Q2, rounding=ROUND_HALF_UP)), 'confirmed_paid': str(paid.quantize(Q2, rounding=ROUND_HALF_UP)),
                         'remaining_proof': str((due-paid).quantize(Q2, rounding=ROUND_HALF_UP)), 'source': tax['source']}, 'income_tax', 'pending_execution')
    return tasks


def _suspended_orders(db, account_id, as_of):
    """未来日期挂起单据（#83）：到期未确认和未到期都列出，避免长期无人处理。

    挂起单据不进库存/凭证，也不会出现在报表里；若只靠报表巡检就会永久漏看，
    因此这里按订单状态直接枚举。到期后提示确认，未到期提示尚未生效。
    """
    tasks = []
    sources = (
        (models.SaleOrder, EntityType.SALE_ORDER.value, "sale_date_l1", "销售单", "/sales-customers"),
        (models.PurchaseOrder, EntityType.PURCHASE_ORDER.value, "purchase_date_l1", "采购单",
         "/supply-chain?tab=purchases&order={order_id}"),
    )
    for model, kind, date_field, label, route_template in sources:
        rows = db.query(model).filter(
            model.account_id == account_id,
            model.status == OrderStatus.SUSPENDED,
        ).all()
        for order in rows:
            route = route_template.format(order_id=order.id)
            raw_date = getattr(order, date_field)
            day = raw_date.date() if isinstance(raw_date, datetime) else raw_date
            due = day <= as_of
            reason = (
                f"业务日期 {day.isoformat()} 已到期，尚未确认入账；"
                "确认后转入已完成并补记库存与凭证"
                if due else
                f"业务日期 {day.isoformat()} 为未来日期，单据挂起不参与本期出数；到期后需人工确认"
            )
            tasks.append(_task(
                f"suspended:{kind}:{order.id}", "suspended_order",
                f"{label} {order.order_no} · 挂起待确认", reason, route,
                {"order_id": order.id, "order_type": kind, "status": order.status,
                 "business_date": day.isoformat(), "due": due,
                 "total_price": str(order.total_price_l1)},
                day, day,
                status="pending_execution" if due else "pending_confirmation",
            ))
    return tasks


def _discrepancies(db, account_id, as_of):
    """无票采购后补发票的差额登记（#316）：pending 行逐条出待办。

    差额只提示成本口径待人工决定，处理走调整凭证或红冲重录等既有命令，
    系统不自动调账；行置 resolved 后这里不再出任务，待办随之消除。
    """
    tasks = []
    rows = db.query(models.PurchaseInvoiceDiscrepancy).filter(
        models.PurchaseInvoiceDiscrepancy.account_id == account_id,
        models.PurchaseInvoiceDiscrepancy.status == PurchaseInvoiceDiscrepancyStatus.PENDING,
    ).all()
    for row in rows:
        day = row.created_at.date() if row.created_at is not None else None
        if day is not None and day > as_of:
            continue
        tasks.append(_task(
            f'invoice_discrepancy:{row.id}', 'invoice_discrepancy',
            f'采购单 #{row.purchase_order_id} · 后补发票差额未处理',
            f'发票 {row.invoice_total_l1} 元与采购 {row.purchase_total_l1} 元差 '
            f'{row.difference_l1} 元，差额未处理，成本口径待人工决定；'
            '处理走调整凭证或红冲重录，系统不自动调账',
            f'/supply-chain?tab=purchases&order={row.purchase_order_id}',
            {'discrepancy_id': row.id, 'invoice_id': row.invoice_id,
             'purchase_order_id': row.purchase_order_id,
             'invoice_total': str(row.invoice_total_l1),
             'purchase_total': str(row.purchase_total_l1),
             'difference': str(row.difference_l1)},
            day, day))
    return tasks


def _identity(db, account_id, as_of):
    """身份不可判定时给出补录待办；不用账本当前身份顶替历史身份。"""
    from services.taxpayer_history import resolve_identity_record
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        return []
    try:
        resolve_identity_record(db, account, as_of)
    except BusinessError as error:
        if error.code is not ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED:
            raise
        return [_task(
            'taxpayer-identity:backfill', 'taxpayer_identity', '纳税人身份待补录',
            str(error), '/', {'account_id': account_id, 'ref_date': as_of.isoformat(),
                              'reason': (error.data or {}).get('reason')},
            None, None, 'vat')]
    return []


def taxpayer_identity(db, account_id, period_end):
    if period_end in ('None', None):
        return {'type': 'unverified', 'source': '缺少所属期，历史身份待核实'}
    from services.taxpayer_history import historical_taxpayer_type_record_by_account
    try:
        record = historical_taxpayer_type_record_by_account(db, account_id, period_end)
    except BusinessError as error:
        if error.code is ErrorCode.ACCOUNT_NOT_FOUND:
            return {'type': 'unverified', 'source': '账本不存在，历史身份待核实'}
        return {'type': 'unverified', 'source': '缺少覆盖所属期的身份历史，不用当前身份推断历史征期'}
    label = '初始身份' if record['source'] == 'initial' else '身份历史'
    return {'type': record['taxpayer_type_l3'],
            'source': f"{label} {record['effective_period']}"}


def _reversed_expense_payments(db, account_id, as_of):
    """已冲红费用仍有未冲销付款：付款资金仍有效，登记待核，避免静默保留。

    冲红费用不会自动冲红付款或退款；付款被冲红后该项自动消除。
    """
    from services.payable_status import active_payments_for_expense
    tasks = []
    expenses = db.query(models.Expense).filter(
        models.Expense.account_id == account_id,
        models.Expense.is_reversed == True,  # noqa: E712 - 与列默认值比较，语义是「已冲红」
    ).order_by(models.Expense.id).all()
    for expense in expenses:
        raw_day = expense.expense_date_l1
        day = raw_day.date() if isinstance(raw_day, datetime) else raw_day
        if day is not None and day > as_of:
            continue
        pending = active_payments_for_expense(db, account_id, expense.id)
        if not pending:
            continue
        total = sum((Decimal(item["amount"]) for item in pending), Decimal("0.00")).quantize(
            Q2, rounding=ROUND_HALF_UP)
        payment_ids = [item["id"] for item in pending]
        tasks.append(_task(
            f"expense_pending_payment:{expense.id}", "reversed_expense_payment",
            f"费用 #{expense.id} 已冲红 · 仍有付款 {total:.2f} 元待处理",
            f"该费用已冲红，但付款 {'、'.join(f'#{pid}' for pid in payment_ids)} 仍有效"
            f"（合计 {total:.2f} 元）；若为录错，请在资金流水页冲红对应付款；"
            "若已实际退款，请按实际退款事实登记，不要静默保留",
            "/funds/transactions?tab=payment",
            {"expense_id": expense.id, "payment_ids": payment_ids,
             "amount": f"{total:.2f}"},
            day, day))
    return tasks


def list_business_todos(db, account_id, as_of):
    """任何来源失败时整体明确失败，避免把部分清单冒充全部完成。"""
    try:
        tasks = [task for reader in (_identity, _intakes, _depreciation, _settlements, _invoices,
                                     _declared_unpaid, _suspicious_inventory, _suspended_orders,
                                     _discrepancies, _reversed_expense_payments, _reports)
                 for task in reader(db, account_id, as_of)]
        decisions = db.query(TodoDecision).filter_by(account_id=account_id).order_by(TodoDecision.id).all()
        by_key = {}
        for row in decisions:
            by_key.setdefault(row.task_key, []).append(row)
        for task in tasks:
            history = by_key.get(task['key'], [])
            latest = history[-1] if history else None
            task['decision_revision'] = latest.revision if latest else 0
            task['decision_history'] = [{'revision': row.revision, 'fingerprint': row.fingerprint,
                **row.payload, 'operator': row.operator, 'created_at': row.created_at.isoformat()} for row in history]
            same = [row for row in history if row.fingerprint == task['fingerprint']]
            # #74 分两层认领：暂缓/恢复是低后果意图，按稳定身份 task_key 认领——用户照待办提示
            # 去补事实会让 kind/title/reason/base_status 一起漂，若仍要求指纹相等，暂缓会被自己
            # 的补录动作吞掉且无提示。确认期限等高后果决定仍只认指纹相等的行（same），
            # 内容变了就失效，不给"为修暂缓把审计口径一起放宽"留口子。
            intents = [row for row in history if row.payload['action'] in TODO_INTENT_ACTIONS]
            high_stakes = [row for row in history if row.payload['action'] not in TODO_INTENT_ACTIONS]
            task['decision'] = task['decision_history'][-1] if history else None
            task['decision_stale'] = bool(high_stakes) and not any(
                row.fingerprint == task['fingerprint'] for row in high_stakes)
            task['status'] = (task['base_status'] if not intents else
                'deferred' if intents[-1].payload['action'] == 'defer' else task['base_status'])
            task['taxpayer_identity'] = taxpayer_identity(db, account_id, task['period_end'])
            deadlines = [row.payload['deadline'] for row in same if row.payload.get('deadline')]
            deadline = deadlines[-1] if deadlines else None
            if deadline and task['period_end'] is None:
                task['period_start'], task['period_end'] = deadline['period_start'], deadline['period_end']
                task['taxpayer_identity'] = taxpayer_identity(db, account_id, deadline['period_end'])
            verified = deadline is not None and deadline['taxpayer_type'] == task['taxpayer_identity']['type'] and deadline['taxpayer_type'] == taxpayer_identity(db, account_id, deadline['period_start'])['type']
            task['deadline'] = {'status': 'confirmed' if verified else 'unverified', 'due_on': deadline['due_on'] if verified else None,
                'source': deadline['source'] if deadline else '期限来源待核实',
                'overdue': as_of > date.fromisoformat(deadline['due_on']) if verified else None}
        # 排序读富化后的 status/deadline，键尾带 key 保证同一份数据顺序确定。
        tasks.sort(key=_sort_key)
        return {'account_id': account_id, 'as_of': as_of.isoformat(), 'items': tasks, 'active_count': sum(task['status'] != 'deferred' for task in tasks),
            'note': '仅反映本地已登记业务与证据；未登记不代表外部未办理，完成事项自动消除。'}
    except BusinessError:
        raise
    except Exception:
        logging.getLogger('inventory').exception('待办来源查询失败')
        raise BusinessError(code=ErrorCode.TODO_QUERY_FAILED)
