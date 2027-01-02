"""报表下钻快照取数：真实总账范围、行列窗口与 FactRequest → FactBundle。

仅取数并调用既有纯装配；不选择历史版本、不读取解释工作流、不写入来源链。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy.orm import Session

import models
from crud.finance._snapshot import LedgerSnapshot
from crud.finance._non_operating import (
    CLASSIFIED_LATE_FEE, UNCLASSIFIED, classify_non_operating_expense,
)
from domain.ledger_sign import signed_by_side
from errors import BusinessError, ErrorCode
from knowledge.case_judgement import INVENTORY_ALL_CALIBER_CODES
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.engine import ReportEngine
from reports.pnl_plans import plan_for
from services.report_contract import (
    STATEMENT_PREFIX, format_amount,
)
from services.report_assembly import (
    AmlLine, IS_COMPOSITE_KEYS, NonOperatingEntry, OpeningFacts,
    CashFlowFacts, CF_BANK_GROUP, CF_CASH_GROUP, ExpenseLineFact, FlowEntry,
    InvoiceFact, PlFallbackLines, StockFact, TaxPayableFacts,
    assemble_trace_components, group_amounts, group_components, merge_amounts,
)
from services.report_facts import FactBundle, FactRequest, plan_request

from utils import _d, Q2, end_of_day
from utils.price import ROUND_HALF_UP
from account_codes import (
    ADMINISTRATIVE_EXPENSES, ASSET_DISPOSAL_GAINS, CITY_CONSTRUCTION_TAX_PAYABLE, CONSUMPTION_TAX_PAYABLE,
    EDUCATION_SURCHARGE_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE, FINANCIAL_EXPENSES, IIT_PAYABLE,
    INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, LAND_VALUE_ADDED_TAX_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE,
    MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME,
    OTHER_BUSINESS_INCOME, OTHER_PAYABLES, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, PROPERTY_TAX_PAYABLE,
    RESOURCE_TAX_PAYABLE, RETAINED_EARNINGS, SELLING_EXPENSES, STAMP_DUTY_PAYABLE,
    TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE, URBAN_LAND_USE_TAX_PAYABLE, VAT_INPUT, VAT_OUTPUT,
    VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER, VEHICLE_AND_VESSEL_TAX_PAYABLE,
)
from operation_result import EntityType
from enums import InvoiceDirection
from source_ref import SourceRef


def trace_line_code(statement: str, line_no) -> str:
    return f'{STATEMENT_PREFIX[statement]}-{line_no}'


def find_trace_row(report: dict, statement: str, line: str) -> dict:
    rows = report.get(statement) or []
    for row in rows:
        if str(row.get('line_no')) == str(line):
            return row
        if trace_line_code(statement, row.get('line_no')).lower() == str(line).lower():
            return row
    raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                        data={'details': f'找不到报表行：{statement}/{line}'})


def trace_amount(row: dict, column: str):
    value = row.get(column)
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def trace_periods(report: dict, statement: str, column: str):
    """与报表列口径一致的追溯区间；年初列包含当天正式期初凭证。"""
    periods = report.get('periods') or {}
    if statement == 'balance_sheet' and column == 'start_amount':
        start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
        return start, end_of_day(start), start
    if statement != 'balance_sheet' and column == 'cumulative_amount':
        start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
        return start, end_of_day(datetime.strptime(report['period_end'], '%Y-%m-%d')), None
    if statement != 'balance_sheet' and column == 'prior_amount':
        # 上年列与利润表同窗：read_income_statement(prior_start, prior_end)。
        prior_start = periods.get('prior_year_start')
        prior_end = periods.get('prior_year_end')
        if not prior_start or not prior_end:
            return None, None, None
        start = datetime.strptime(prior_start, '%Y-%m-%d')
        return start, end_of_day(datetime.strptime(prior_end, '%Y-%m-%d')), None
    start = datetime.strptime(report['period_start'], '%Y-%m-%d')
    end = end_of_day(datetime.strptime(report['period_end'], '%Y-%m-%d'))
    return start, end, None


def trace_source_scope_error(details="报表凭证来源无法在当前真实总账核实，禁止假认其他账本或省略待核金额；请核对原凭证"):
    return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": details})


def snapshot_ledger_id(sn: LedgerSnapshot) -> int | None:
    # LedgerSnapshot resolves ownership via the existing permanent ledger link.
    return sn.ledger.id if sn.ledger is not None else None


def _aml_rows(db: Session, ids: list[int], *, ledger_id: int | None):
    wanted = set(ids)
    if not wanted:
        return []
    if ledger_id is None:
        raise trace_source_scope_error()
    rows = db.query(AccountMoveLine, AccountMove, LedgerAccount).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(
        AccountMoveLine.id.in_(wanted),
        AccountMove.ledger_id == ledger_id, LedgerAccount.ledger_id == ledger_id,
        AccountMove.state == "posted",
    ).all()
    # A requested contributing line cannot disappear from the result and make
    # a potentially incorrect amount look complete.
    if {line.id for line, _move, _account in rows} != wanted:
        raise trace_source_scope_error()
    return rows


def _aml_line(line, move, account) -> AmlLine:
    """把取回的凭证行 ORM 对象转成装配原料。"""
    return AmlLine(
        id=line.id, debit=_d(line.debit_l2), credit=_d(line.credit_l2),
        account_code=account.code, account_name=account.name,
        account_type=account.account_type, move_id=move.id,
        move_date=str(move.date_l1), move_name=move.name,
        source_type=move.source_type, source_id=move.source_id,
    )


def _aml_lines(db: Session, ids, *, ledger_id: int | None) -> list[AmlLine]:
    return [_aml_line(line, move, account) for line, move, account in
            _aml_rows(db, list(ids), ledger_id=ledger_id)]


def _date_text(value) -> str:
    """取数窗口的日期文本：datetime/date/字符串统一成 'YYYY-MM-DD'。"""
    if value is None:
        return ''
    if isinstance(value, str):
        return value[:10]
    return str(value)[:10]


def _group_components(db: Session, ids: list[int], side: str, group_by_source: bool = False,
                      *, ledger_id: int | None):
    """按科目（或科目+来源）汇总凭证行：取数后交纯装配分组。"""
    return group_components(_aml_lines(db, ids, ledger_id=ledger_id), side, group_by_source=group_by_source)


def _aml_row_map(db: Session, ids, *, ledger_id: int | None) -> dict:
    return {line.id: line for line in _aml_lines(db, sorted(ids), ledger_id=ledger_id)}


def _invoice_item_briefs(db: Session, invoices, *, account_id: int) -> dict[int, dict]:
    """批量取票面行摘要：首行商品名/数量/单价与行数，按票分组。

    「等 N 项」的 N 就是这里的 item_count（InvoiceItem 行数），不是整票金额拆分。
    """
    if any(invoice.account_id != account_id for invoice in invoices):
        raise trace_source_scope_error("报表发票归属无法在本账核实")
    invoice_ids = [invoice.id for invoice in invoices]
    if not invoice_ids:
        return {}
    items = db.query(models.InvoiceItem).filter(
        models.InvoiceItem.invoice_id.in_(invoice_ids),
    ).order_by(models.InvoiceItem.id).all()
    product_ids = {item.product_id for item in items}
    product_names = dict(
        db.query(models.Product.id, models.Product.name).filter(
            models.Product.account_id == account_id,
            models.Product.id.in_(product_ids)).all(),
    ) if product_ids else {}
    if set(product_names) != product_ids:
        raise trace_source_scope_error("报表发票明细商品归属无法在本账核实，请核对历史商品关联")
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


def _group_amounts(db: Session, amounts: dict, *, ledger_id: int | None) -> list[dict]:
    """按科目汇总已定号的凭证行金额：取数后交纯装配分组。"""
    return group_amounts(amounts, _aml_row_map(db, amounts, ledger_id=ledger_id))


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
            for line, _move, _account in _aml_rows(db, ids, ledger_id=snapshot_ledger_id(sn)):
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
        rows = _aml_rows(db, ids, ledger_id=snapshot_ledger_id(sn))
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


def _interest_net_amounts(db: Session, sn: LedgerSnapshot, start, end) -> dict:
    from crud.finance import bank_financial_details
    return bank_financial_details(db, sn.account_id, sn.ledger, start, end)["interest_lines"]


class SnapshotFactSource:
    """生产适配器：按请求把真快照的取数结果装成一个事实包。

    装配（services.report_assembly）只认事实包；本类是它在真实账本上的实现。
    唯一入口 `load(FactRequest) -> FactBundle`：请求里没声明的事实族一律留
    `None`（没要），声明了但查不到才是空集合（要了但是没有）。
    """

    def __init__(self, db: Session, sn: LedgerSnapshot, account_id: int):
        if account_id != sn.account_id:
            raise trace_source_scope_error()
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
        return _aml_lines(self._db, ids, ledger_id=snapshot_ledger_id(self._sn))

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
        return _aml_row_map(self._db, sorted(ids), ledger_id=snapshot_ledger_id(self._sn))

    def _bs_engine_trace(self) -> dict:
        return ReportEngine().execute(BALANCE_SHEET, self._sn, trace=True)

    def _stock_facts(self) -> tuple[StockFact, ...]:
        from domain.stock_valuation import stock_components
        aggregates, _move_ids = stock_components(self._sn.stock_moves())
        if not aggregates:
            return ()
        # A historical StockMove can contain an orphan or foreign Product ID.
        # Only a real Product in the same selected snapshot ledger can prove
        # a product source; never erase the amount to hide the discrepancy.
        proven_ids = {identity for (identity,) in self._db.query(models.Product.id).filter(
            models.Product.account_id == self._sn.account_id,
            models.Product.id.in_(tuple(aggregates)),
        ).all()}
        return tuple(StockFact(product_id=product_id, quantity=quantity, value=value,
                               product_source_verified=product_id in proven_ids)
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
        from services.report_statements import read_cash_flow_statement
        # 适配器按 'YYYY-MM-DD' 字符串取窗口；请求里是 datetime，这里转换一次。
        generated = read_cash_flow_statement(
            self._db, self._account_id,
            _date_text(request.start), _date_text(request.end),
            require_ledger=False)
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
    def _move_line_ids(db: Session, source_type: str, source_ids, *,
                       ledger_id: int | None) -> dict[int, list[int]]:
        """在实际总账内按凭证来源定位分录行，不能用裸来源编号关联其他账本。"""
        source_ids = [sid for sid in source_ids if sid]
        if not source_ids:
            return {}
        if ledger_id is None:
            raise trace_source_scope_error()
        rows = db.query(AccountMove.source_id, AccountMoveLine.id, LedgerAccount.ledger_id).join(
            AccountMoveLine, AccountMoveLine.move_id == AccountMove.id,
        ).outerjoin(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == source_type,
            AccountMove.source_id.in_(source_ids),
            AccountMove.state == "posted",
        ).all()
        grouped = defaultdict(list)
        for source_id, aml_id, account_ledger_id in rows:
            if account_ledger_id != ledger_id:
                raise trace_source_scope_error()
            grouped[source_id].append(aml_id)
        return grouped

    def _invoice_facts(self, invoices, *, role: str, covered_by_id: dict[int, list[int]],
                       orders=None) -> list[InvoiceFact]:
        """把发票 ORM 对象转成票面原料；方向决定对方名称取哪一侧。"""
        if orders is None:
            orders = {}
        if any(order.account_id != self._account_id for order in orders.values()):
            raise trace_source_scope_error("报表发票关联销售单归属无法在本账核实")
        briefs = _invoice_item_briefs(self._db, invoices, account_id=self._account_id)
        customer_ids = {order.customer_id for order in orders.values() if order.customer_id is not None}
        customer_names = dict(
            self._db.query(models.Customer.id, models.Customer.name).filter(
                models.Customer.account_id == self._account_id,
                models.Customer.id.in_(customer_ids)).all()
        ) if customer_ids else {}
        if set(customer_names) != customer_ids:
            raise trace_source_scope_error("报表发票关联客户归属无法在本账核实，请核对历史客户关联")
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
                    customer_names.get(order.customer_id) if order is not None else None),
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
        rows = _aml_rows(self._db, sorted(key_amounts), ledger_id=snapshot_ledger_id(self._sn))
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
            {inv.related_order_id for inv in invoices if inv.id in set(blue_ids)},
            ledger_id=snapshot_ledger_id(self._sn))
        for invoice in invoices:
            if invoice.id in set(blue_ids):
                covered_by_id[invoice.id] = blue_orders.get(invoice.related_order_id, [])
        for red_id, aml_ids in self._move_line_ids(
                self._db, EntityType.INVOICE.value, red_ids,
                ledger_id=snapshot_ledger_id(self._sn)).items():
            covered_by_id[red_id] = aml_ids
        linked_order_ids = {inv.related_order_id for inv in invoices}
        orders = self._db.query(models.SaleOrder).filter(
            models.SaleOrder.account_id == self._account_id,
            models.SaleOrder.id.in_(linked_order_ids),
        ).all()
        if {order.id for order in orders} != linked_order_ids:
            raise trace_source_scope_error()
        return self._invoice_facts(invoices, role='buyer',
                                   covered_by_id=covered_by_id,
                                   orders={order.id: order for order in orders})

    def _expense_line_facts_for(self, key: str, start, end) -> list[ExpenseLineFact]:
        """费用行的原料：已定号凭证行带上费用单分类与费用单关联的进项票。"""
        amounts = _pnl_key_amounts(self._db, self._sn, key, start, end)
        if not amounts:
            return []
        rows = _aml_rows(self._db, sorted(amounts), ledger_id=snapshot_ledger_id(self._sn))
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


def trace_components(db: Session, report: dict, sn: LedgerSnapshot, statement: str,
                    row: dict, column: str, start, end, row_amount=None, *,
                    account_id: int | None = None):
    """这一行的组成项：先按计划取数（一个请求），再交纯装配。

    外面只给「表、行、列、窗口」；取什么、查几次都在适配器里。
    """
    request = plan_request(report, statement, row, column, start, end)
    facts = SnapshotFactSource(db, sn, sn.account_id if account_id is None else account_id).load(request)
    return assemble_trace_components(facts, report, statement, row, column,
                                     start, end, row_amount)
