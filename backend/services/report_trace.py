"""NumberTrace 数字下钻服务：金额只取报表快照，组成项与来源回查总账。

取数（本文件，需要 Session/LedgerSnapshot）与装配（report_assembly，纯计算）
分家：本文件把快照与账簿查询取成原料，装配口只吃已取好的数据。
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

import models
from crud.finance._snapshot import LedgerSnapshot
from crud.finance._non_operating import (
    CLASSIFIED_LATE_FEE, UNCLASSIFIED, classify_non_operating_expense,
)
from domain.ledger_sign import signed_by_side
from errors import BusinessError, ErrorCode
from knowledge.case_judgement import (CaseContext, INVENTORY_ALL_CALIBER_CODES,
                                   attach_case_judgements)
from knowledge.report_rows import row_data_keys
from knowledge.resolver import RuleVersionConflict, load_records, resolve_target
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from models_knowledge import KnowledgeRuleGap
from models_reporting import (
    ReportBaselineDecision, ReportEvidence, ReportEvidenceReview, ReportExplanationDraft,
    ReportSourceLink, ReportVersion, ReportWarning,
)
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.engine import ReportEngine
from reports.pnl_plans import plan_for
from services.report_contract import (
    DEFAULT_COLUMN, STATEMENT_LABELS, STATEMENT_PREFIX, STATEMENTS,
    format_amount, load_warning, resolve_report_target, serialize_explanation,
    serialize_source_link, serialize_warnings,
)
from services.report_assembly import (
    AmlLine, IS_COMPOSITE_KEYS, NonOperatingEntry, OpeningFacts,
    CashFlowFacts, CF_BANK_GROUP, CF_CASH_GROUP, ExpenseLineFact, FlowEntry,
    InvoiceFact, PlFallbackLines, StockFact, TaxPayableFacts,
    assemble_trace_components, collect_unknowns, component_attribution,
    component_change_rows, group_amounts, group_components, merge_amounts,
    trace_balance, trace_source_summary,
)
from services.report_facts import FactBundle, FactRequest, plan_request
# 测试与既有调用方从本模块导入 coverage 判定；实现在装配口。
from services.report_assembly import resolve_coverage_status  # noqa: F401 再导出

from services.report_labels import warning_check_label
from services.knowledge_rules import describe_rule_refs
from services.report_metrics import review_history_rows
from services.report_versions import current_report
from utils import _d, Q2, end_of_day
from utils.price import ROUND_HALF_UP
from utils.period import quarter_start_of_date
from account_codes import ACCUMULATED_DEPRECIATION, ADMINISTRATIVE_EXPENSES, ASSET_DISPOSAL_GAINS, CITY_CONSTRUCTION_TAX_PAYABLE, CONSUMPTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE, FINANCIAL_EXPENSES, IIT_PAYABLE, INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, LAND_VALUE_ADDED_TAX_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, OTHER_PAYABLES, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, PROPERTY_TAX_PAYABLE, RESOURCE_TAX_PAYABLE, RETAINED_EARNINGS, SELLING_EXPENSES, STAMP_DUTY_PAYABLE, TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE, TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_CONSUMPTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_ENVIRONMENTAL, TAX_SURCHARGE_LAND_VALUE_ADDED, TAX_SURCHARGE_LOCAL_EDUCATION, TAX_SURCHARGE_PROPERTY, TAX_SURCHARGE_RESOURCE, TAX_SURCHARGE_STAMP_DUTY, TAX_SURCHARGE_URBAN_LAND_USE, TAX_SURCHARGE_VEHICLE_AND_VESSEL, URBAN_LAND_USE_TAX_PAYABLE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER, VEHICLE_AND_VESSEL_TAX_PAYABLE
from operation_result import EntityType
from enums import InvoiceDirection
from source_ref import SOURCE_DISPLAY_FIELDS, SourceRef, collect_source_gaps

logger = logging.getLogger('inventory')

# 应交税费明细科目到税种目标的映射；只覆盖 #36 已有税种规则的核心税种。
# 消费税、资源税等科目只取科目规则，不硬套到增值税/附加税目标。
ACCOUNT_TAX_TYPES = {
    VAT_OUTPUT: 'vat', VAT_INPUT: 'vat', VAT_SMALL_SCALE: 'vat',
    VAT_UNPAID_TRANSFER: 'vat', VAT_UNPAID: 'vat',
    INCOME_TAX_PAYABLE: 'cit', IIT_PAYABLE: 'iit',
    CITY_CONSTRUCTION_TAX_PAYABLE: 'surcharge', EDUCATION_SURCHARGE_PAYABLE: 'surcharge', LOCAL_EDUCATION_SURCHARGE_PAYABLE: 'surcharge',
}
# 利润表行到税种目标：金额没有税种明细科目时仍能引用对应税种规则。
LINE_TAX_TYPES = {
    ('income_statement', 3): ('surcharge',),
    ('income_statement', 6): ('surcharge',),
    ('income_statement', 10): ('surcharge',),
    ('income_statement', 31): ('cit',),
}


def _line_code(statement: str, line_no) -> str:
    return f'{STATEMENT_PREFIX[statement]}-{line_no}'


def _find_row(report: dict, statement: str, line: str) -> dict:
    rows = report.get(statement) or []
    for row in rows:
        if str(row.get('line_no')) == str(line):
            return row
        if _line_code(statement, row.get('line_no')).lower() == str(line).lower():
            return row
    raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                        data={'details': f'找不到报表行：{statement}/{line}'})


def _amount(row: dict, column: str):
    value = row.get(column)
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _trace_periods(report: dict, statement: str, column: str):
    """与报表列口径一致的追溯区间；年初列包含当天正式期初凭证。"""
    periods = report.get('periods') or {}
    if statement == 'balance_sheet' and column == 'start_amount':
        start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
        return start, end_of_day(start), start
    if statement != 'balance_sheet' and column == 'cumulative_amount':
        start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
        return start, end_of_day(datetime.strptime(report['period_end'], '%Y-%m-%d')), None
    if statement != 'balance_sheet' and column == 'prior_amount':
        # 上年列与生成器同窗：generate_income_statement(prior_start, prior_end)。
        prior_start = periods.get('prior_year_start')
        prior_end = periods.get('prior_year_end')
        if not prior_start or not prior_end:
            return None, None, None
        start = datetime.strptime(prior_start, '%Y-%m-%d')
        return start, end_of_day(datetime.strptime(prior_end, '%Y-%m-%d')), None
    start = datetime.strptime(report['period_start'], '%Y-%m-%d')
    end = end_of_day(datetime.strptime(report['period_end'], '%Y-%m-%d'))
    return start, end, None


def _aml_rows(db: Session, ids: list[int]):
    if not ids:
        return []
    return db.query(AccountMoveLine, AccountMove, LedgerAccount).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.id.in_(ids)).all()


def _aml_line(line, move, account) -> AmlLine:
    """把取回的凭证行 ORM 对象转成装配原料。"""
    return AmlLine(
        id=line.id, debit=_d(line.debit_l2), credit=_d(line.credit_l2),
        account_code=account.code, account_name=account.name,
        account_type=account.account_type, move_id=move.id,
        move_date=str(move.date_l1), move_name=move.name,
        source_type=move.source_type, source_id=move.source_id,
    )


def _aml_lines(db: Session, ids) -> list[AmlLine]:
    return [_aml_line(line, move, account) for line, move, account in _aml_rows(db, list(ids))]


def _date_text(value) -> str:
    """取数窗口的日期文本：datetime/date/字符串统一成 'YYYY-MM-DD'。"""
    if value is None:
        return ''
    if isinstance(value, str):
        return value[:10]
    return str(value)[:10]


def _group_components(db: Session, ids: list[int], side: str, group_by_source: bool = False):
    """按科目（或科目+来源）汇总凭证行：取数后交纯装配分组。"""
    return group_components(_aml_lines(db, ids), side, group_by_source=group_by_source)


def _aml_row_map(db: Session, ids) -> dict:
    return {line.id: line for line in _aml_lines(db, sorted(ids))}


def _invoice_item_briefs(db: Session, invoices) -> dict[int, dict]:
    """批量取票面行摘要：首行商品名/数量/单价与行数，按票分组。

    「等 N 项」的 N 就是这里的 item_count（InvoiceItem 行数），不是整票金额拆分。
    """
    invoice_ids = [invoice.id for invoice in invoices]
    if not invoice_ids:
        return {}
    items = db.query(models.InvoiceItem).filter(
        models.InvoiceItem.invoice_id.in_(invoice_ids),
    ).order_by(models.InvoiceItem.id).all()
    product_ids = {item.product_id for item in items}
    product_names = dict(
        db.query(models.Product.id, models.Product.name).filter(
            models.Product.id.in_(product_ids)).all(),
    ) if product_ids else {}
    grouped = defaultdict(list)
    for item in items:
        grouped[item.invoice_id].append(item)
    return {
        invoice_id: {
            'first_item_name': product_names.get(rows[0].product_id),
            'first_item_quantity': str(rows[0].quantity_l1),
            'first_item_unit_price': format_amount(_d(rows[0].unit_price_l1)),
            'item_count': len(rows),
        }
        for invoice_id, rows in grouped.items()
    }


def _group_amounts(db: Session, amounts: dict) -> list[dict]:
    """按科目汇总已定号的凭证行金额：取数后交纯装配分组。"""
    return group_amounts(amounts, _aml_row_map(db, amounts))


# ═══════════════════════════════════════════════════════════════
# 利润表取数键 → 凭证行金额：科目与方向只从 DSL 编译（reports/pnl_plans.py），
# 这里不再维护第二份「键 → 科目」的平行表。
# ═══════════════════════════════════════════════════════════════

def _parts_amounts(db: Session, sn: LedgerSnapshot, parts, start, end) -> dict:
    """按计划里的 part 取凭证行金额：与引擎 `_resolve_composite` 同一套定号。

    part.side 的语义是「取这个方向的原始金额」再乘 sign，不是「取净额」：
    - debit  → 取借方金额；
    - credit → 取贷方金额；
    - 其它（net / credit_net）→ 取 signed_by_side(..., 'debit') 的净额。
    同一行出现在多个 part 里时按各自的方向与符号累加（这是 DSL 的真实声明，
    如营业收入用 credit+1 与 debit-1 两个 part 表达「贷方减借方」）。
    """
    merged = defaultdict(Decimal)
    for part in parts:
        for code in part.codes:
            if part.prefix:
                _debit, _credit, ids = sn.trace_pnl_dc_prefix(code, start, end)
            else:
                _debit, _credit, ids = sn.trace_pnl_dc(code, start, end)
            for line, _move, _account in _aml_rows(db, ids):
                if part.side == 'debit':
                    take = _d(line.debit_l2)
                elif part.side == 'credit':
                    take = _d(line.credit_l2)
                else:
                    take = signed_by_side(_d(line.debit_l2), _d(line.credit_l2), 'debit')
                if take:
                    merged[line.id] += take * part.sign
    return dict(merged)


def _pnl_key_amounts(db: Session, sn: LedgerSnapshot, key: str, start, end) -> dict:
    """一个利润表取数键的凭证行定号金额；科目/方向/类别全部来自 DSL 计划。"""
    if key in IS_COMPOSITE_KEYS:
        merged = defaultdict(Decimal)
        for child in IS_COMPOSITE_KEYS[key]:
            merge_amounts(merged, _pnl_key_amounts(db, sn, child, start, end))
        return dict(merged)

    plan = plan_for(key)
    if plan is None:
        return {}

    if plan.kind == 'expense_category':
        parts = plan.parts
        codes = parts[0].codes if parts else ()
        return _expense_detail_amounts(db, sn, codes, plan.categories, start, end)

    if plan.kind == 'bank_financial':
        return _interest_net_amounts(db, sn, start, end)

    merged = _parts_amounts(db, sn, plan.parts, start, end)
    if plan.fallback_codes and sum(merged.values(), Decimal('0')) == 0:
        # 与利润表口径一致：主科目净额为 0 时回退到 DSL 声明的明细子科目。
        sub = defaultdict(Decimal)
        for code in plan.fallback_codes:
            _debit, _credit, ids = sn.trace_pnl_dc(code, start, end)
            for line, _move, _account in _aml_rows(db, ids):
                amount = signed_by_side(_d(line.debit_l2), _d(line.credit_l2), 'debit')
                if amount:
                    sub[line.id] += amount
        if sum(sub.values(), Decimal('0')) != 0:
            return dict(sub)
    return merged


def _expense_detail_amounts(db: Session, sn: LedgerSnapshot, codes, categories,
                            start, end) -> dict:
    """费用明细取数：科目内只留费用单类别命中给定集合的凭证行。

    类别集合来自 DSL 的 ExpenseCategory 声明（同义词在 DSL 里列全），
    本函数只做「按已声明的类别过滤」，不按名称猜分类。
    """
    amounts = {}
    for code in codes:
        _debit, _credit, ids = sn.trace_pnl_dc(code, start, end)
        rows = _aml_rows(db, ids)
        source_ids = {move.source_id for _line, move, _account in rows
                      if move.source_type == EntityType.EXPENSE.value and move.source_id}
        if not source_ids:
            continue
        expenses = db.query(models.Expense).filter(
            models.Expense.account_id == sn.account_id,
            models.Expense.id.in_(source_ids),
        ).all()
        by_id = {expense.id: expense.category for expense in expenses}
        for line, move, _account in rows:
            if move.source_type != EntityType.EXPENSE.value \
                    or by_id.get(move.source_id) not in categories:
                continue
            amount = signed_by_side(_d(line.debit_l2), _d(line.credit_l2), 'debit')
            if amount:
                amounts[line.id] = amount
    return amounts


def _bank_interest_move_ids(db: Session, move_ids: list[int]) -> set[int]:
    """生成器第 19 行口径：银行流水来源（冲红回根）且方向为 inflow 的凭证。"""
    if not move_ids:
        return set()
    moves = db.query(AccountMove).filter(AccountMove.id.in_(move_ids)).all()
    origin_ids = {(move.reversed_entry_id or move.id) for move in moves}
    inflow_origins = {
        row[0] for row in db.query(AccountMove.id).join(
            models.BankTransaction, models.BankTransaction.id == AccountMove.source_id,
        ).filter(
            AccountMove.id.in_(origin_ids),
            AccountMove.source_type == EntityType.BANK_ENTRY.value,
            models.BankTransaction.transaction_type == 'inflow',
        ).all()
    }
    return {move.id for move in moves
            if (move.reversed_entry_id or move.id) in inflow_origins}


def _interest_net_amounts(db: Session, sn: LedgerSnapshot, start, end) -> dict:
    """第 19 行利息组成项：与 _bank_financial_details 同口径，只算银行流水利息。

    行金额只含 inflow 利息；把手续费等 6603 全额算进来会触发缩放虚构金额。
    """
    _debit, _credit, ids = sn.trace_pnl_dc(FINANCIAL_EXPENSES, start, end)
    rows = _aml_rows(db, ids)
    keep = _bank_interest_move_ids(db, [move.id for _line, move, _account in rows])
    amounts = {}
    for line, move, _account in rows:
        if move.id not in keep:
            continue
        amount = signed_by_side(_d(line.debit_l2), _d(line.credit_l2), 'debit')
        if amount:
            amounts[line.id] = amount
    return amounts




class SnapshotFactSource:
    """生产适配器：按请求把真快照的取数结果装成一个事实包。

    装配（services.report_assembly）只认事实包；本类是它在真实账本上的实现。
    唯一入口 `load(FactRequest) -> FactBundle`：请求里没声明的事实族一律留
    `None`（没要），声明了但查不到才是空集合（要了但是没有）。
    """

    def __init__(self, db: Session, sn: LedgerSnapshot, account_id: int):
        self._db = db
        self._sn = sn
        self._account_id = account_id

    def load(self, request: FactRequest) -> FactBundle:
        return FactBundle(
            ledger_lines=self._ledger_lines(request),
            balance_sheet_trace=(self._bs_engine_trace()
                                 if request.want_balance_sheet_trace else None),
            stock_facts=(self._stock_facts() if request.want_stock_facts else None),
            opening_facts=(self._opening_facts(request.opening_keys)
                           if request.opening_keys else None),
            pnl_amounts=(self._pnl_amounts(request)
                         if request.statement == 'income_statement'
                         or request.pnl_keys else None),
            non_operating_lines=(self._non_operating_lines(request)
                                 if request.want_non_operating else None),
            income_tax_expense_lines=(self._income_tax_expense_lines(request)
                                      if request.want_income_tax_expense else None),
            cash_flow_facts=(self._cf_statement(request) if request.cf_codes
                             or request.cf_include_opening else None),
            other_payable_lines=(self._cumulative_lines([OTHER_PAYABLES])
                                 if request.want_other_payable else None),
            inventory_lines=(self._cumulative_lines(INVENTORY_ALL_CALIBER_CODES)
                             if request.want_inventory else None),
            tax_payable_facts=(self._tax_payable_facts()
                               if request.want_tax_payable else None),
            retained_year_lines=(self._cumulative_lines(
                [PROFIT_FOR_YEAR, PROFIT_DISTRIBUTION, RETAINED_EARNINGS])
                if request.want_retained_year else None),
            pl_fallback_lines=(self._pl_fallback_lines()
                               if request.want_pl_fallback else None),
            revenue_invoices=(self._revenue_invoice_facts(request)
                              if request.want_revenue_invoices else None),
            expense_lines=(self._expense_line_facts(request)
                           if request.expense_keys else None),
        )

    # ── 事实族实现 ──

    def _lines(self, ids) -> list[AmlLine]:
        return _aml_lines(self._db, ids)

    def _ledger_lines(self, request: FactRequest) -> dict:
        """本次请求引用到的凭证行一次取全：引擎追溯 + 各取数键 + 各凭证行桶。

        一次取全，装配层按需挑——这样装配不需要为了拿行再回调取数口。
        """
        ids = set()
        if request.want_balance_sheet_trace:
            for entry in self._bs_engine_trace().values():
                for item in entry.get('contributions') or []:
                    if item.get('aml_id') is not None:
                        ids.add(item['aml_id'])
        if request.pnl_keys:
            for amounts in self._pnl_amounts(request).values():
                ids.update(amounts)
        # 凭证行桶：装配只拿 AmlLine，所以要在这里一并取全
        if request.want_other_payable:
            ids.update(line.id for line in self._cumulative_lines([OTHER_PAYABLES]))
        if request.want_inventory:
            ids.update(line.id for line in
                       self._cumulative_lines(INVENTORY_ALL_CALIBER_CODES))
        if request.want_retained_year:
            ids.update(line.id for line in self._cumulative_lines(
                [PROFIT_FOR_YEAR, PROFIT_DISTRIBUTION, RETAINED_EARNINGS]))
        if request.want_tax_payable:
            tax_facts = self._tax_payable_facts()
            for lines in (tax_facts.vat_credit_lines, tax_facts.vat_debit_lines,
                          tax_facts.surcharge_lines, tax_facts.income_tax_lines):
                ids.update(line.id for line in lines)
        if request.want_pl_fallback:
            fallback = self._pl_fallback_lines()
            ids.update(line.id for line in fallback.revenue_lines)
            ids.update(line.id for line in fallback.expense_lines)
        if request.want_income_tax_expense:
            ids.update(line.id for line in self._income_tax_expense_lines(request))
        if request.want_revenue_invoices:
            for fact in self._revenue_invoice_facts(request):
                ids.update(fact.covered_aml_ids)
        if request.expense_keys:
            for expense_facts in self._expense_line_facts(request).values():
                ids.update(fact.aml.id for fact in expense_facts)
        return _aml_row_map(self._db, sorted(ids))

    def _bs_engine_trace(self) -> dict:
        return ReportEngine().execute(BALANCE_SHEET, self._sn, trace=True)

    def _stock_facts(self) -> tuple[StockFact, ...]:
        from reports.inventory import stock_components
        aggregates, _move_ids = stock_components(self._sn.stock_moves())
        return tuple(StockFact(product_id=product_id, quantity=quantity, value=value)
                     for product_id, (quantity, value) in aggregates.items())

    def _opening_facts(self, keys) -> dict:
        opening = self._sn.opening_balance
        if not opening:
            return {}
        facts = {}
        for key in keys:
            amount = _d(getattr(opening, key, 0))
            if amount == 0:
                continue
            facts[key] = OpeningFacts(amount=amount, date=str(opening.date_l1),
                                      ref_id=opening.id)
        return facts

    def _pnl_amounts(self, request: FactRequest) -> dict:
        return {key: _pnl_key_amounts(self._db, self._sn, key, request.start, request.end)
                for key in request.pnl_keys}

    def _non_operating_lines(self, request: FactRequest) -> tuple:
        classification = classify_non_operating_expense(
            self._db, self._sn.ledger, self._sn.account_id, request.start, request.end)
        status_map = {
            CLASSIFIED_LATE_FEE: NonOperatingEntry.CLASSIFIED,
            UNCLASSIFIED: NonOperatingEntry.UNCLASSIFIED,
        }
        return tuple(NonOperatingEntry(
            code=line.code, amount=line.amount, move_id=line.move_id,
            move_name=line.move_name, move_date=line.move_date,
            source_type=line.source_type, source_id=line.source_id,
            status=status_map.get(line.classification, NonOperatingEntry.KNOWN_OTHER),
            reason=line.reason, advance_id=line.advance_id,
            advance_no=line.advance_no, advancer_name=line.advancer_name,
            advance_description=line.advance_description,
        ) for line in classification.lines)

    def _income_tax_expense_lines(self, request: FactRequest) -> tuple:
        _dbt, _crd, ids = self._sn.trace_pnl_dc(
            INCOME_TAX_EXPENSE, request.start, request.end)
        return tuple(self._lines(ids))

    def _cf_statement(self, request: FactRequest) -> CashFlowFacts:
        from crud.finance.cash_flow import generate_cash_flow_statement
        # legacy 生成器按 'YYYY-MM-DD' 字符串取窗口；请求里是 datetime，这里转换一次。
        generated = generate_cash_flow_statement(
            self._db, self._account_id,
            _date_text(request.start), _date_text(request.end))
        sources = generated.get('detail_sources') or {}
        bank_ids, cash_ids = set(), set()
        for payloads in sources.values():
            for payload in payloads:
                ref = SourceRef.from_mapping(payload)
                if ref is None:
                    continue
                if ref.matches(EntityType.BANK_ENTRY):
                    bank_ids.add(ref.normalized_id)
                elif ref.matches(EntityType.CASH_FLOW):
                    cash_ids.add(ref.normalized_id)
        bank_map = {row.id: row for row in (
            self._db.query(models.BankTransaction).filter(
                models.BankTransaction.account_id == self._account_id,
                models.BankTransaction.id.in_(bank_ids)).all() if bank_ids else [])}
        cash_map = {row.id: row for row in (
            self._db.query(models.CashFlowTransaction).filter(
                models.CashFlowTransaction.account_id == self._account_id,
                models.CashFlowTransaction.id.in_(cash_ids)).all() if cash_ids else [])}
        wanted = set(request.cf_codes)
        entries = []
        for code, payloads in sources.items():
            if code not in wanted:
                continue
            for payload in payloads:
                ref = SourceRef.from_mapping(payload)
                if ref is None:
                    continue
                if ref.matches(EntityType.BANK_ENTRY):
                    txn = bank_map.get(ref.normalized_id)
                    if txn is None:
                        continue
                    entries.append(FlowEntry(
                        code=code, kind=CF_BANK_GROUP, ref_payload=payload,
                        txn_type=txn.transaction_type, amount=_d(txn.amount_l1),
                        date=str(txn.transaction_date_l1), description=txn.description))
                elif ref.matches(EntityType.CASH_FLOW):
                    txn = cash_map.get(ref.normalized_id)
                    if txn is None:
                        continue
                    entries.append(FlowEntry(
                        code=code, kind=CF_CASH_GROUP, ref_payload=payload,
                        txn_type=txn.type, amount=_d(txn.amount_l1),
                        date=str(txn.transaction_date_l1), description=txn.description))
        return CashFlowFacts(opening_balance=_d(generated.get('beginning_cash_balance')),
                             flow_entries=tuple(entries))

    def _cumulative_lines(self, codes, *, prefix: bool = False) -> tuple:
        """按科目范围取年初至今的凭证行；prefix=True 时连带子科目。"""
        ids = []
        for code in codes:
            if prefix:
                _dbt, _crd, line_ids = self._sn.trace_cum_dc_prefix(code)
            else:
                _dbt, _crd, line_ids = self._sn.trace_cum_dc(code)
            ids.extend(line_ids)
        return tuple(self._lines(ids))

    def _tax_payable_facts(self) -> TaxPayableFacts:
        return TaxPayableFacts(
            self._cumulative_lines([VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID]),
            self._cumulative_lines([VAT_INPUT, VAT_UNPAID_TRANSFER]),
            self._cumulative_lines([
                CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE,
                LOCAL_EDUCATION_SURCHARGE_PAYABLE, CONSUMPTION_TAX_PAYABLE,
                RESOURCE_TAX_PAYABLE, LAND_VALUE_ADDED_TAX_PAYABLE,
                PROPERTY_TAX_PAYABLE, URBAN_LAND_USE_TAX_PAYABLE,
                VEHICLE_AND_VESSEL_TAX_PAYABLE, STAMP_DUTY_PAYABLE,
                ENVIRONMENTAL_PROTECTION_TAX_PAYABLE,
            ]),
            self._cumulative_lines([INCOME_TAX_PAYABLE, IIT_PAYABLE]),
        )

    def _pl_fallback_lines(self) -> PlFallbackLines:
        revenue = self._cumulative_lines([
            MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME, NON_OPERATING_INCOME,
            ASSET_DISPOSAL_GAINS,
        ])
        # 税金及附加按主科目 + 子科目一并取：明细科目 6403xx 不在主科目精确匹配里
        expenses = self._cumulative_lines([
            MAIN_BUSINESS_COST, ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES,
            FINANCIAL_EXPENSES, INCOME_TAX_EXPENSE, NON_OPERATING_EXPENSES,
            TAX_LATE_FEE_EXPENSE,
        ]) + self._cumulative_lines([TAXES_AND_SURCHARGES_EXPENSE], prefix=True)
        return PlFallbackLines(tuple(revenue), tuple(expenses))

    def _revenue_invoice_facts(self, request: FactRequest) -> tuple:
        return tuple(self._revenue_invoice_facts_for(request.start, request.end))

    def _expense_line_facts(self, request: FactRequest) -> dict:
        return {key: tuple(self._expense_line_facts_for(key, request.start, request.end))
                for key in request.expense_keys}

    # ═══ 下钻到发票与费用分类（#223）的取数 ═══

    @staticmethod
    def _move_line_ids(db: Session, source_type: str, source_ids) -> dict[int, list[int]]:
        """按凭证来源定位凭证行：{source_id: [aml_id]}，没有凭证的来源不出现。"""
        source_ids = [sid for sid in source_ids if sid]
        if not source_ids:
            return {}
        rows = db.query(AccountMove.source_id, AccountMoveLine.id).join(
            AccountMoveLine, AccountMoveLine.move_id == AccountMove.id,
        ).filter(
            AccountMove.source_type == source_type,
            AccountMove.source_id.in_(source_ids),
        ).all()
        grouped = defaultdict(list)
        for source_id, aml_id in rows:
            grouped[source_id].append(aml_id)
        return grouped

    def _invoice_facts(self, invoices, *, role: str, covered_by_id: dict[int, list[int]],
                       orders=None) -> list[InvoiceFact]:
        """把发票 ORM 对象转成票面原料；方向决定对方名称取哪一侧。"""
        if orders is None:
            orders = {}
        briefs = _invoice_item_briefs(self._db, invoices)
        facts = []
        for invoice in sorted(invoices, key=lambda inv: (str(inv.issue_date_l1), inv.id)):
            if role == 'buyer':
                counterparty = invoice.buyer_name or invoice.counterparty_name
            else:
                counterparty = invoice.seller_name or invoice.counterparty_name
            order = orders.get(invoice.related_order_id)
            is_red = invoice.is_red_invoice
            business_date = None
            if is_red and invoice.original_business_date_l1 is not None:
                business_date = str(invoice.original_business_date_l1)[:10]
            elif order is not None:
                business_date = str(order.sale_date_l1)[:10]
            tax_rate = _d(invoice.tax_rate_l1) if invoice.tax_rate_l1 is not None else None
            brief = briefs.get(invoice.id, {})
            facts.append(InvoiceFact(
                invoice_id=invoice.id,
                invoice_no=invoice.invoice_no,
                direction=invoice.direction,
                invoice_type=invoice.invoice_type,
                amount_without_tax=_d(invoice.amount_without_tax_l1),
                tax_amount=_d(invoice.tax_amount_l1),
                amount_with_tax=_d(invoice.amount_with_tax_l1),
                tax_rate=str(tax_rate.normalize()) if tax_rate is not None else None,
                issue_date=str(invoice.issue_date_l1)[:10],
                business_date=business_date,
                counterparty_name=counterparty or '',
                counterparty_role=role,
                counterparty_master_name=(
                    order.customer.name if order is not None and order.customer else None),
                is_red=is_red,
                change_type=invoice.change_type_l1 if is_red else None,
                change_date=(str(invoice.change_date_l1) if is_red
                             and invoice.change_date_l1 is not None else None),
                booked_date=(str(invoice.booked_date_l1) if is_red
                             and invoice.booked_date_l1 is not None else None),
                first_item_name=brief.get('first_item_name'),
                first_item_quantity=brief.get('first_item_quantity'),
                first_item_unit_price=brief.get('first_item_unit_price'),
                item_count=brief.get('item_count', 0),
                covered_aml_ids=tuple(covered_by_id.get(invoice.id, ())),
            ))
        return facts

    def _revenue_invoice_facts_for(self, start, end) -> list[InvoiceFact]:
        """收入行的发票原料：销项票经关联销售单覆盖收入凭证行。

        蓝票的凭证行来自其关联销售单的凭证（凭证来源 sale_order）；红字票的
        冲销凭证来源 invoice、标识是红票本身（凭证 source_model 写发票族，
        按红票 id 查得回）。两边都只做「票 ↔ 凭证行」的覆盖定位，不在此处
        定号，金额对账由装配层与行金额完成。
        """
        key_amounts = _pnl_key_amounts(self._db, self._sn, 'revenue', start, end)
        if not key_amounts:
            return []
        rows = _aml_rows(self._db, sorted(key_amounts))
        order_ids = {move.source_id for _line, move, _account in rows
                     if move.source_type == EntityType.SALE_ORDER.value and move.source_id}
        invoices = self._db.query(models.Invoice).filter(
            models.Invoice.account_id == self._account_id,
            models.Invoice.direction == InvoiceDirection.OUT,
            models.Invoice.related_order_type == EntityType.SALE_ORDER.value,
            models.Invoice.related_order_id.in_(order_ids),
        ).order_by(models.Invoice.id).all() if order_ids else []
        if not invoices:
            return []
        blue_ids = [inv.id for inv in invoices if inv.related_original_invoice_id is None]
        red_ids = [inv.id for inv in invoices if inv.related_original_invoice_id is not None]
        covered_by_id = {}
        blue_orders = self._move_line_ids(
            self._db, EntityType.SALE_ORDER.value,
            {inv.related_order_id for inv in invoices if inv.id in set(blue_ids)})
        for invoice in invoices:
            if invoice.id in set(blue_ids):
                covered_by_id[invoice.id] = blue_orders.get(invoice.related_order_id, [])
        for red_id, aml_ids in self._move_line_ids(
                self._db, EntityType.INVOICE.value, red_ids).items():
            covered_by_id[red_id] = aml_ids
        orders = self._db.query(models.SaleOrder).filter(
            models.SaleOrder.id.in_({inv.related_order_id for inv in invoices}),
        ).all() if invoices else []
        return self._invoice_facts(invoices, role='buyer',
                                   covered_by_id=covered_by_id,
                                   orders={order.id: order for order in orders})

    def _expense_line_facts_for(self, key: str, start, end) -> list[ExpenseLineFact]:
        """费用行的原料：已定号凭证行带上费用单分类与费用单关联的进项票。"""
        amounts = _pnl_key_amounts(self._db, self._sn, key, start, end)
        if not amounts:
            return []
        rows = _aml_rows(self._db, sorted(amounts))
        expense_ids = {move.source_id for _line, move, _account in rows
                       if move.source_type == EntityType.EXPENSE.value and move.source_id}
        expenses = {expense.id: expense for expense in (
            self._db.query(models.Expense).filter(
                models.Expense.account_id == self._account_id,
                models.Expense.id.in_(expense_ids),
            ).all() if expense_ids else [])}
        invoices_by_expense = defaultdict(list)
        if expense_ids:
            linked = self._db.query(models.Invoice).filter(
                models.Invoice.account_id == self._account_id,
                models.Invoice.direction == InvoiceDirection.IN,
                models.Invoice.related_order_type == EntityType.EXPENSE.value,
                models.Invoice.related_order_id.in_(expense_ids),
            ).order_by(models.Invoice.id).all()
            for invoice in linked:
                invoices_by_expense[invoice.related_order_id].append(invoice)
        covered_by_id = {invoice.id: [] for linked in invoices_by_expense.values()
                         for invoice in linked}
        invoice_facts = self._invoice_facts(
            [invoice for linked in invoices_by_expense.values() for invoice in linked],
            role='seller', covered_by_id=covered_by_id)
        facts_by_invoice = {fact.invoice_id: fact for fact in invoice_facts}
        facts = []
        for line, move, account in rows:
            expense = (expenses.get(move.source_id)
                       if move.source_type == EntityType.EXPENSE.value else None)
            linked_invoices = (invoices_by_expense.get(expense.id, ())
                               if expense is not None else ())
            facts.append(ExpenseLineFact(
                aml=_aml_line(line, move, account),
                amount=amounts[line.id],
                expense_id=expense.id if expense else None,
                category=expense.category if expense else None,
                expense_description=expense.description if expense else None,
                invoices=tuple(facts_by_invoice[invoice.id]
                               for invoice in linked_invoices
                               if invoice.id in facts_by_invoice),
            ))
        return facts


def _components_for(db: Session, report: dict, sn: LedgerSnapshot, statement: str,
                    row: dict, column: str, start, end, row_amount=None, *,
                    account_id: int | None = None):
    """这一行的组成项：先按计划取数（一个请求），再交纯装配。

    外面只给「表、行、列、窗口」；取什么、查几次都在适配器里。
    """
    request = plan_request(report, statement, row, column, start, end)
    facts = SnapshotFactSource(db, sn, account_id or sn.account_id).load(request)
    return assemble_trace_components(facts, report, statement, row, column,
                                     start, end, row_amount)


def _warnings_for(db: Session, account_id: int, anchor: str, line_code: str, column: str,
                  version=None):
    """警告按属期锚点归属；version_id 只是保存时点，不改变同一行看到的警告集合。"""
    rows = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.row_code == line_code,
        ReportWarning.column_code.in_((column, '')),
        ReportWarning.anchor_key == anchor,
    ).order_by(ReportWarning.id).all()
    return serialize_warnings(db, account_id, rows)


def _drafts_for(db: Session, account_id: int, anchor: str, statement: str, line_code: str,
                version=None):
    line_no = line_code.split('-')[-1]
    query = db.query(ReportExplanationDraft).filter(
        ReportExplanationDraft.account_id == account_id,
        ReportExplanationDraft.anchor_key == anchor,
        ReportExplanationDraft.target_key.in_(
            (f'{statement}:{line_code}', f'{statement}:{line_no}', line_code)),
    )
    query = (query.filter(ReportExplanationDraft.version_id == version.id) if version is not None
             else query.filter(ReportExplanationDraft.version_id.is_(None)))
    return [serialize_explanation(db, row) for row in query.order_by(ReportExplanationDraft.id).all()]


ROW_SOURCE_TARGET_TYPES = ('report_line', 'trace_line')


def version_source_target_key(statement: str, line_code: str, version_id: int) -> str:
    """版本固化链的行定位键：行次锚带版本号，链随版本留存，不被下一次保存覆盖。"""
    return f'{statement}:{line_code}@v{version_id}'


def _row_source_links(db: Session, account_id: int, statement: str, line_code: str,
                      version=None) -> list[dict]:
    """读取报表行级来源链接；没有来源时返回空列表，不伪造。"""
    line_no = line_code.split('-')[-1]
    keys = [f'{statement}:{line_code}', f'{statement}:{line_no}', line_code]
    if version is not None:
        keys.append(version_source_target_key(statement, line_code, version.id))
    rows = db.query(ReportSourceLink).filter(
        ReportSourceLink.account_id == account_id,
        ReportSourceLink.target_type.in_(ROW_SOURCE_TARGET_TYPES),
        ReportSourceLink.target_key.in_(keys),
    ).order_by(ReportSourceLink.id).all()
    return [serialize_source_link(row) for row in rows]


# 有可读单号列且按账本隔离的原表；其余类型（费用/付款/收款/现金流水/期初）没有编号列，
# 取不到可读标识就由界面落显式缺口，不退化成显示数据库主键（#237）。
SOURCE_DISPLAY_MODELS = {
    EntityType.INVOICE.value: models.Invoice,
    EntityType.PERSONAL_ADVANCE.value: models.PersonalAdvance,
    EntityType.BANK_ENTRY.value: models.BankTransaction,
}


def _display_ref_index(db: Session, account_id: int,
                       wanted: dict[str, set[int]]) -> dict[tuple[str, str], str]:
    """按来源类型批量回查可读单号，返回 (类型, 标识文本) → 单号。"""
    index: dict[tuple[str, str], str] = {}
    for source_type, ids in wanted.items():
        model = SOURCE_DISPLAY_MODELS.get(source_type)
        field = SOURCE_DISPLAY_FIELDS.get(source_type)
        if model is None or not ids:
            continue
        rows = db.query(model.id, getattr(model, field)).filter(
            model.account_id == account_id, model.id.in_(ids)).all()
        for row_id, value in rows:
            text = str(value or '').strip()
            if text:
                index[(source_type, str(row_id))] = text
    return index


def attach_display_refs(db: Session, account_id: int, payloads: list[dict]) -> None:
    """给来源字典补可读单据标识：载荷已带单号就直取，否则按类型批量回查原表。"""
    pending: dict[str, set[int]] = defaultdict(set)
    for payload in payloads:
        field = SOURCE_DISPLAY_FIELDS.get(str(payload.get('source_type')))
        if not field or payload.get('display_ref'):
            continue
        if str(payload.get(field) or '').strip():
            payload['display_ref'] = str(payload[field]).strip()
            continue
        ref = SourceRef.of(payload.get('source_type'), payload.get('source_id'))
        if ref is not None and ref.normalized_id is not None:
            pending[ref.source_type].add(ref.normalized_id)
    index = _display_ref_index(db, account_id, pending)
    for payload in payloads:
        if payload.get('display_ref'):
            continue
        text = index.get((str(payload.get('source_type')), str(payload.get('source_id'))))
        if text:
            payload['display_ref'] = text


def build_version_source_chain(db: Session, account_id: int,
                               report: dict) -> dict[tuple[str, str], list[dict]]:
    """按快照各表默认列算出每一行的可回查来源链，供版本固化一次性落库。

    只收来源引用构得出的链接（类型与标识成对且标识非空）；构不出的是显式缺口，
    由下钻的 unknowns 呈现，不写成查不回原表的假链接。浏览式下钻不调用这里。
    """
    chain: dict[tuple[str, str], list[dict]] = {}
    for statement in STATEMENTS:
        column = DEFAULT_COLUMN[statement]
        start, end, opening_at = _trace_periods(report, statement, column)
        sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                            period_end=end, opening_at=opening_at)
        for row in report.get(statement) or []:
            amount = _amount(row, column)
            if amount is None or amount == 0:
                continue
            components = _components_for(db, report, sn, statement, row, column, start, end,
                                         amount, account_id=account_id)
            refs: list[dict] = []
            seen: set[tuple[str, int | str]] = set()
            for component in components:
                for source in component.get('sources') or []:
                    ref = SourceRef.from_mapping(source)
                    if ref is None or (ref.source_type, ref.source_id) in seen:
                        continue
                    seen.add((ref.source_type, ref.source_id))
                    refs.append({
                        'source_type': ref.source_type, 'source_id': ref.source_id,
                        'amount': source.get('amount'), 'period': source.get('period'),
                        'note': str(source.get('note') or '')[:2000],
                    })
            if refs:
                chain[(statement, _line_code(statement, row.get('line_no')))] = refs
    return chain


def _previous_period(report_type: str, period_start: str) -> tuple[str, str]:
    """同类型前一期间：月报→上月，季报→上季度，年报→上一年。"""
    start = date.fromisoformat(period_start)
    if report_type == 'monthly':
        prior_end = start - timedelta(days=1)
        return prior_end.replace(day=1).isoformat(), prior_end.isoformat()
    if report_type == 'quarterly':
        prior_end = start - timedelta(days=1)
        prior_start = quarter_start_of_date(prior_end)
        return prior_start.isoformat(), prior_end.isoformat()
    return date(start.year - 1, 1, 1).isoformat(), date(start.year - 1, 12, 31).isoformat()


def _saved_version_for_period(db: Session, account_id: int, report_type: str,
                              period_start: str, period_end: str):
    """同账本、同类型、同属期的最新保存版本；没有时保持 None。"""
    return db.query(ReportVersion).filter(
        ReportVersion.account_id == account_id,
        ReportVersion.report_type == report_type,
        ReportVersion.period_start == period_start,
        ReportVersion.period_end == period_end,
    ).order_by(ReportVersion.id.desc()).first()


def _change_direction(change) -> str:
    if change is None:
        return 'unknown'
    return 'increase' if change > 0 else 'decrease' if change < 0 else 'unchanged'


def _column_components(db: Session, account_id: int, report: dict, statement: str,
                       row: dict, column: str) -> list[dict]:
    """按指定列（年初/期末）重新计算组成项；与下钻口径共用同一快照规则。"""
    start, end, opening_at = _trace_periods(report, statement, column)
    sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                        period_end=end, opening_at=opening_at)
    return _components_for(db, report, sn, statement, row, column, start, end,
                           _amount(row, column), account_id=account_id)


def _historical_comparisons(db: Session, account_id: int, version, live_report, statement: str,
                            line_no, column: str, baseline=None):
    """历史报表原件核对值的三列对照；差异只作历史衔接，不进入本期利润。"""
    if version is None:
        return [], None
    evidence_rows = db.query(ReportEvidence).filter(
        ReportEvidence.account_id == account_id,
        ReportEvidence.version_id == version.id,
        ReportEvidence.kind == 'historical_report',
    ).order_by(ReportEvidence.id).all()
    if not evidence_rows:
        return [], None
    if live_report is None:
        live_report = current_report(db, account_id, version.report_type,
                                     version.reference_date)
    rows = []
    for evidence in evidence_rows:
        review = db.query(ReportEvidenceReview).filter(
            ReportEvidenceReview.account_id == account_id,
            ReportEvidenceReview.evidence_id == evidence.id,
        ).order_by(ReportEvidenceReview.revision.desc()).first()
        if review is None:
            continue
        for item in review_history_rows(version.snapshot, live_report, review.payload or {}):
            if (item.get('statement') != statement or item.get('line_no') != line_no
                    or item.get('column') != column):
                continue
            rows.append({
                'evidence_id': evidence.id,
                'filename': evidence.filename,
                'revision': review.revision,
                **item,
                'effect': '历史报表原件只用于衔接核对；差异作为历史衔接差异保留，'
                          '不进入本期利润，不自动改账。',
            })
    if not rows:
        return [], None
    note = ('历史报表原件只用于衔接核对；external 与 saved/current 的差异是历史衔接差异，'
            '不进入本期利润，不自动改账。')
    if baseline and baseline.get('baseline_decision_id'):
        note += f"已有基准决定 #{baseline['baseline_decision_id']} 保留该差异。"
    return rows, note


def _comparison_base(report: dict, statement: str) -> dict:
    return {
        'current_period': f"{report['period_start']}~{report['period_end']}",
        'current_label': '期末' if statement == 'balance_sheet' else '本期',
        'prior_label': '年初' if statement == 'balance_sheet' else '上期',
        'readonly': True,
        'note': '变化解释只读：不改变金额，也不自动生成结论。',
    }


def _comparison_for(db: Session, account_id: int, report: dict, version, statement: str,
                    row: dict, column: str, components: list[dict], baseline=None) -> dict:
    """期末 vs 年初（资产负债表）或本期 vs 同类型前一期间（利润表/现金流量表）。"""
    if column == 'prior_amount':
        return {
            'available': False,
            'reason': '上年列不与本期/上期比较；请下钻本期或本年累计列查看变化。',
            'component_changes': [], 'historical': [], 'readonly': True,
            'note': '变化解释只读：不改变金额，也不自动生成结论。',
        }
    report_type = report.get('report_type') or 'monthly'
    current_components = components
    prior_components = []
    if statement == 'balance_sheet':
        current_amount = _amount(row, 'end_amount')
        prior_amount = _amount(row, 'start_amount')
        prior_period = (report.get('periods') or {}).get('year_start')
        basis, basis_label = 'year_start', '期末 vs 年初'
        prior_source, prior_source_label, prior_version_id = (
            'report_snapshot', '报表年初列', None)
        if components:
            if column == 'start_amount':
                prior_components = components
                current_components = _column_components(
                    db, account_id, report, statement, row, 'end_amount')
            else:
                prior_components = _column_components(
                    db, account_id, report, statement, row, 'start_amount')
    else:
        current_amount = _amount(row, column)
        prior_start, prior_end = _previous_period(report_type, report['period_start'])
        saved = _saved_version_for_period(db, account_id, report_type, prior_start, prior_end)
        if saved is not None:
            prior_report = saved.snapshot
            prior_source, prior_source_label, prior_version_id = (
                'saved_version', '保存版本', saved.id)
        else:
            prior_report = current_report(db, account_id, report_type, prior_end)
            prior_source, prior_source_label, prior_version_id = (
                'recalculated', '实时重算', None)
        prior_row = _find_row(prior_report, statement, row.get('line_no'))
        prior_amount = _amount(prior_row, column)
        prior_period = f'{prior_start}~{prior_end}'
        basis, basis_label = 'prior_period', '本期 vs 上期'
        if components:
            p_start, p_end, p_opening = _trace_periods(prior_report, statement, column)
            sn = LedgerSnapshot(db, account_id, bs_cutoff=p_end, period_start=p_start,
                                period_end=p_end, opening_at=p_opening)
            prior_components = _components_for(
                db, prior_report, sn, statement, prior_row, column, p_start, p_end,
                prior_amount, account_id=account_id)

    change = ((current_amount - prior_amount).quantize(Q2, rounding=ROUND_HALF_UP)
              if current_amount is not None and prior_amount is not None else None)
    changes = component_change_rows(current_components or [], prior_components or [],
                                     current_amount, prior_amount)
    evidence_version = version
    if evidence_version is None:
        evidence_version = _saved_version_for_period(
            db, account_id, report_type, report['period_start'], report['period_end'])
    historical, historical_note = _historical_comparisons(
        db, account_id, evidence_version, report if version is None else None,
        statement, row.get('line_no'), column, baseline,
    )
    comparison = {
        **_comparison_base(report, statement),
        'available': True,
        'basis': basis,
        'basis_label': basis_label,
        'prior_period': prior_period,
        'current_amount': format_amount(current_amount),
        'prior_amount': format_amount(prior_amount),
        'change_amount': format_amount(change),
        'change_direction': _change_direction(change),
        'prior_source': prior_source,
        'prior_source_label': prior_source_label,
        'prior_version_id': prior_version_id,
        'component_changes': changes,
        **component_attribution(changes, change),
        'historical': historical,
        'historical_note': historical_note,
    }
    if statement == 'balance_sheet' and column == 'start_amount':
        comparison['note'] = '本区块按本行期末与年初列对比，与当前查看的年初列无关；变化解释只读。'
    return comparison


def _baseline_diff(db: Session, account_id: int, period_end: str, statement: str,
                   line_code: str, version=None):
    query = db.query(ReportBaselineDecision).filter(
        ReportBaselineDecision.account_id == account_id,
        ReportBaselineDecision.period == period_end,
        ReportBaselineDecision.scope.in_((statement, 'all')),
    )
    if version is not None:
        # 旧报表仍按它当时绑定的基准版本解释，不被新修订静默覆盖。
        query = query.filter(ReportBaselineDecision.baseline_version_id == version.id)
    else:
        query = query.filter(ReportBaselineDecision.status.in_(('active', 'superseded')))
    rows = query.order_by(ReportBaselineDecision.revision.desc()).all()
    for row in rows:
        for item in row.difference_items or []:
            if item.get('line_code') == line_code or str(item.get('line_no')) == line_code.split('-')[-1]:
                return {'baseline_decision_id': row.id, **item}
    return None


def _conflict_rule(code, details: str) -> dict:
    """规则元数据不可解析时的降级提示，不阻断金额下钻。"""
    title = ('规则版本冲突' if code == ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT
             else '规则来源冲突')
    return {
        'id': 'RULE-CONFLICT', 'title': title,
        'source': details, 'source_clause': '',
        'effective_period': '', 'status': 'conflict',
        'gap_reason': details, 'conditions': {}, 'targets': [],
    }


def rules_for_trace(db: Session, rule_ids, as_of=None, account_id=None) -> list[dict]:
    """下钻用规则元数据；来源/版本冲突降级为一行提示，不阻断金额下钻。"""
    try:
        return describe_rule_refs(db, rule_ids, as_of=as_of, account_id=account_id)
    except BusinessError as exc:
        if exc.code not in (ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT,
                            ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT):
            raise
        return [_conflict_rule(exc.code, exc.data.get('details', '') or exc.message)]


def _account_target_keys(code: str) -> list[str]:
    """科目目标键：先精确科目，再逐级上溯到上级科目（640302 → 640301 → 6403）。"""
    text = str(code or '').strip()
    keys = [text] if text else []
    while len(text) > 4:
        text = text[:-2]
        keys.append(text)
    return keys


def _target_rule_ids(records, target_type: str, target_key: str, *, as_of,
                     account_id) -> list[str]:
    """用现有 resolver 取目标期末有效版本，只返回 rule_id。"""
    return [record.rule.rule_id for record in resolve_target(
        records, target_type, target_key, as_of=as_of, account_id=account_id,
    )]


def _gap_reasons(db: Session, target_type: str, keys) -> dict[str, str]:
    """批量读取显式缺口的说明，避免逐项查询。"""
    wanted = [key for key in dict.fromkeys(keys) if key]
    if not wanted:
        return {}
    rows = db.query(KnowledgeRuleGap).filter(
        KnowledgeRuleGap.target_type == target_type,
        KnowledgeRuleGap.target_key.in_(wanted),
    ).order_by(KnowledgeRuleGap.id).all()
    reasons = {}
    for row in rows:
        reasons.setdefault(row.target_key, row.reason)
    return reasons


def _component_gap_reason(code: str, reasons: dict[str, str]) -> str:
    for key in _account_target_keys(code):
        if reasons.get(key):
            return reasons[key]
    return '知识库没有该科目的生效规则'


def _rules_for_components(db: Session, components: list[dict], statement: str,
                          line_no, *, as_of: str, account_id: int) -> dict:
    """按报表行/科目/税种目标解析当前有效规则编号，并回填每个组成项。

    只引用 rule_id，不复制规则正文；目标期末没有生效版本时不虚构规则。
    返回规则编号、税种规则编号和缺口说明，供抽屉显示“规则待补充”的依据。
    """
    records = load_records(db)
    cache: dict[tuple[str, str], list[str]] = {}

    def ids_for(target_type: str, target_key: str) -> list[str]:
        key = (target_type, target_key)
        if key not in cache:
            cache[key] = _target_rule_ids(records, target_type, target_key,
                                          as_of=as_of, account_id=account_id)
        return cache[key]

    line_key = f'{statement}:{line_no}'
    rule_ids = set(ids_for('report_line', line_key))
    tax_types = set(LINE_TAX_TYPES.get((statement, line_no), ()))
    account_codes = []
    account_ids: dict[str, set[str]] = {}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        if not code or code in account_ids:
            continue
        account_codes.append(code)
        account_ids[code] = {
            rule_id for key in _account_target_keys(code)
            for rule_id in ids_for('account', key)
        }
        tax_type = ACCOUNT_TAX_TYPES.get(code)
        if tax_type:
            tax_types.add(tax_type)
    tax_ids = {tax_type: set(ids_for('tax_type', tax_type)) for tax_type in tax_types}
    all_tax_ids = {rule_id for ids in tax_ids.values() for rule_id in ids}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        ids = set(account_ids.get(code, ()))
        tax_type = ACCOUNT_TAX_TYPES.get(code)
        component_tax_ids = set(tax_ids.get(tax_type, ()))
        ids.update(component_tax_ids)
        item['rule_ids'] = sorted(ids)
        item['tax_rule_ids'] = sorted(component_tax_ids)
        rule_ids.update(ids)
    rule_ids.update(all_tax_ids)

    account_gap_keys = [key for code in account_codes for key in _account_target_keys(code)]
    account_gaps = _gap_reasons(db, 'account', account_gap_keys)
    for item in components:
        if not item.get('rule_ids'):
            item['gap_reason'] = _component_gap_reason(
                str(item.get('account_code') or '').strip(), account_gaps)

    line_gap = _gap_reasons(db, 'report_line', [line_key]).get(line_key, '')
    return {'rule_ids': sorted(rule_ids), 'tax_rule_ids': sorted(all_tax_ids),
            'line_gap_reason': line_gap}


def _line_no_from_code(line) -> int | None:
    try:
        return int(str(line).rsplit('-', 1)[-1])
    except (TypeError, ValueError):
        return None


def _synthetic_warning_for(db: Session, account_id: int, *, statement: str, line: str,
                           column: str | None, version_id: int | None,
                           anchor: str | None):
    line_code = _line_code(statement, 0)
    if str(line).upper() not in (line_code.upper(), '0'):
        return None
    query = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.row_code == line_code,
    )
    if column:
        query = query.filter(ReportWarning.column_code.in_((column, '')))
    if anchor:
        query = query.filter(ReportWarning.anchor_key == anchor)
    elif version_id is not None:
        query = query.filter(ReportWarning.version_id == version_id)
    rows = query.order_by(ReportWarning.id).all()
    if not rows:
        return None
    if len(rows) > 1:
        raise BusinessError(
            code=ErrorCode.REPORT_TRACE_INVALID,
            data={'details': f'虚拟行 {line_code} 对应多条警告，请从警告工作台指定 warning_id'},
        )
    return rows[0]


def build_number_trace(db: Session, account_id: int, *, statement: str, line: str,
                       column: str | None = None, version_id: int | None = None,
                       anchor: str | None = None, warning_id: int | None = None) -> dict:
    if statement not in STATEMENTS:
        raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                            data={'details': f'不支持的报表：{statement}'})
    if warning_id is not None:
        warning = load_warning(db, account_id, warning_id)
        if _line_no_from_code(line) == 0:
            expected = _line_code(statement, 0)
            if str(warning.row_code).upper() != expected.upper():
                raise BusinessError(
                    code=ErrorCode.REPORT_TRACE_INVALID,
                    data={'details': f'警告行次与下钻行次不一致：{warning.row_code}/{expected}'},
                )
            return build_warning_trace(db, account_id, warning=warning,
                                       statement=statement, column=column)
    elif _line_no_from_code(line) == 0:
        warning = _synthetic_warning_for(
            db, account_id, statement=statement, line=line, column=column,
            version_id=version_id, anchor=anchor,
        )
        if warning is not None:
            return build_warning_trace(db, account_id, warning=warning,
                                       statement=statement, column=column)
    report, version, resolved_anchor, fingerprint = resolve_report_target(
        db, account_id, version_id=version_id, anchor=anchor,
    )
    row = _find_row(report, statement, line)
    column = column or DEFAULT_COLUMN[statement]
    row_amount = _amount(row, column)
    line_code = _line_code(statement, row.get('line_no'))

    period_start = report['period_start']
    period_end = report['period_end']
    start, end, opening_at = _trace_periods(report, statement, column)

    sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                        period_end=end, opening_at=opening_at)
    components = _components_for(db, report, sn, statement, row, column, start, end,
                                 row_amount, account_id=account_id)
    difference, coverage = trace_balance(row_amount, components)
    warnings = _warnings_for(db, account_id, resolved_anchor, line_code, column, version=version)
    drafts = _drafts_for(db, account_id, resolved_anchor, statement, line_code, version=version)
    baseline = _baseline_diff(db, account_id, period_end, statement, line_code, version=version)
    draft_rule_ids = {rule for draft in drafts for rule in (draft.get('rule_ids') or [])}
    rule_meta = {'tax_rule_ids': [], 'line_gap_reason': ''}
    try:
        rule_meta = _rules_for_components(
            db, components, statement, row.get('line_no'),
            as_of=period_end, account_id=account_id,
        )
        rule_ids = set(rule_meta['rule_ids']) | draft_rule_ids
        rules = rules_for_trace(db, sorted(rule_ids), as_of=period_end, account_id=account_id)
    except RuleVersionConflict:
        logger.exception('报表行规则版本冲突 statement=%s line=%s', statement, line)
        rules = [_conflict_rule(
            ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT,
            '规则版本冲突，需人工核对规则生效期；金额下钻不受影响')]
    pending_gap = rule_meta.get('line_gap_reason') or '知识库没有该报表行的生效规则'
    for rule in rules:
        if rule.get('id') == 'RULE-PENDING':
            rule['gap_reason'] = rule.get('gap_reason') or pending_gap
    account_type = str(getattr(db.get(models.Account, account_id), 'type', '') or '')
    attach_case_judgements(rules, CaseContext(
        statement=statement,
        line_no=row.get('line_no'),
        column=column,
        amount=row_amount,
        components=tuple(components),
        report=report,
        snapshot=sn,
        start=start,
        end=end,
        account_type=account_type,
    ))
    unknowns = collect_unknowns(report, row, difference, row_amount)
    # 来源标识为空的组成项已在装配处落为缺口，行级再汇总一次，不能只留在组成项里
    unknowns.extend(collect_source_gaps(components))
    keys = row_data_keys(statement, row.get('line_no'))
    if not components:
        unknowns.insert(0, {
            'code': 'no_data_keys' if not keys else 'no_components',
            'item': row.get('name'), 'amount': None,
            'message': ('该报表行没有取数键，系统无法拆出逐笔组成项；金额不能当作0解释'
                        if not keys else
                        '该报表行有取数键，但本期没有可列示的逐笔组成项；空白或0不代表已经核对'),
        })
    source_links = _row_source_links(db, account_id, statement, line_code, version)
    # 可读单据标识在出口层补齐：票面已带单号就直取，否则按类型回查原表（#237）
    attach_display_refs(db, account_id, [
        *source_links,
        *(source for item in components for source in (item.get('sources') or [])),
    ])
    source_summary = trace_source_summary(components, source_links)
    formula = ' + '.join(
        f"{item['label']} {item['amount']}" for item in components
    ) if components else str(row.get('name') or '')
    try:
        comparison = _comparison_for(db, account_id, report, version, statement, row,
                                     column, components, baseline)
    except BusinessError as exc:
        # 变化解释是只读附加信息，不能阻断金额与组成项下钻。
        comparison = {
            'available': False,
            'reason': f'变化解释暂不可用：{exc.message}',
            'component_changes': [], 'historical': [], 'readonly': True,
            'note': '变化解释只读：不改变金额，也不自动生成结论。',
        }

    return {
        'amount': format_amount(row_amount),
        'unit': '元',
        'period': f'{period_start}~{period_end}',
        'statement': statement,
        'statement_label': STATEMENT_LABELS[statement],
        'line': {'code': line_code, 'label': row.get('name'), 'row': row.get('line_no')},
        'column': column,
        'formula': formula,
        'components': components,
        'difference': {'amount': format_amount(difference), 'reason': None if difference in (None, 0)
                       else ('没有逐笔组成项，整行金额保留为未解释来源' if not components
                             else '组成项与报表金额差额，保留为未解释来源')},
        'unexplained_balance': format_amount(difference),
        'unknowns': unknowns,
        'rules': rules,
        'tax_rule_ids': rule_meta.get('tax_rule_ids', []),
        'source_summary': source_summary,
        'source_links': source_links,
        'comparison': comparison,
        'baseline_diff': baseline,
        'warnings': warnings,
        'explanation_drafts': drafts,
        'status': coverage,
        'coverage_status': coverage,
        'anchor_key': resolved_anchor,
        'version_id': version.id if version else None,
        'report_fingerprint': fingerprint,
    }


def _synthetic_components(db: Session, warning: ReportWarning) -> list[dict]:
    if warning.check_code != 'missing_depreciation':
        return []
    from services.business_readiness import missing_depreciation
    try:
        as_of = datetime.strptime(warning.period_end, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return []
    label = str(warning.field_label or '').strip()
    rows = [
        row for row in missing_depreciation(db, warning.account_id, as_of)
        if not label or row.get('asset_name') == label
    ]
    return [{
        'label': f"{row.get('asset_name') or label or '固定资产'} 缺折旧",
        'amount': '待确认',
        'period': '、'.join(row.get('periods') or []),
        'account_code': ACCUMULATED_DEPRECIATION,
        'rule_ids': ['ACC-GL-1602'],
        'tax_rule_ids': [],
        'gap_reason': '',
        'sources': [],
        'note': '该资产存在未计提折旧月份，需按正式计提入口处理',
    } for row in rows]


def build_warning_trace(db: Session, account_id: int, *, warning: ReportWarning,
                        statement: str, column: str | None = None) -> dict:
    """虚拟警告行的下钻：只展示警告来源，不查询不存在的报表第 0 行。"""
    if warning.version_id is not None:
        report, version, resolved_anchor, fingerprint = resolve_report_target(
            db, account_id, version_id=warning.version_id)
    else:
        report, version, resolved_anchor, fingerprint = resolve_report_target(
            db, account_id, anchor=warning.anchor_key)
    column = column or warning.column_code or DEFAULT_COLUMN[statement]
    period_start = warning.period_start or report.get('period_start')
    period_end = warning.period_end or report.get('period_end')
    components = _synthetic_components(db, warning)
    warnings = serialize_warnings(db, account_id, [warning])
    drafts = _drafts_for(db, account_id, resolved_anchor, statement,
                         warning.row_code, version=version)
    rule_ids = ['ACC-GL-1602'] if warning.check_code == 'missing_depreciation' else []
    rules = rules_for_trace(db, rule_ids, as_of=period_end, account_id=account_id)
    check_label = warning_check_label(warning.check_code)
    source_text = warning.source_text or '无原文'
    unknowns = [{
        'code': 'synthetic_warning',
        'item': warning.field_label or warning.row_code,
        'amount': None,
        'message': (f'内部校验“{check_label}”：{source_text}；'
                    '该警告不是报表行，不能按报表行拆金额或当作0。'),
    }]
    return {
        'amount': None,
        'unit': warning.unit or '元',
        'period': f'{period_start}~{period_end}',
        'statement': statement,
        'statement_label': STATEMENT_LABELS[statement],
        'line': {'code': warning.row_code,
                 'label': warning.field_label or warning.row_code, 'row': 0},
        'column': column,
        'formula': source_text,
        'components': components,
        'difference': {'amount': None, 'reason': '该警告不是报表行，没有报表金额可对差额'},
        'unexplained_balance': None,
        'unknowns': unknowns,
        'rules': rules,
        'tax_rule_ids': [],
        'source_summary': source_text,
        'source_links': [],
        'comparison': {
            'available': False,
            'reason': '该警告来自内部校验，不是报表行，没有上期/年初报表行可对比',
            'component_changes': [], 'historical': [], 'readonly': True,
            'note': '变化解释只读：不改变金额，也不自动生成结论。',
        },
        'baseline_diff': None,
        'warnings': warnings,
        'explanation_drafts': drafts,
        'status': 'unknown',
        'coverage_status': 'unknown',
        'anchor_key': resolved_anchor,
        'version_id': version.id if version else None,
        'report_fingerprint': fingerprint,
        'synthetic_warning': True,
    }


class ReportTraceService:
    """网页、报表页和 Agent 共用的数字下钻入口。"""

    @staticmethod
    def trace(db: Session, account_id: int, **kwargs) -> dict:
        return build_number_trace(db, account_id, **kwargs)
