"""下钻组成项装配：纯计算层，不连数据库。

「取数」（需要 Session/LedgerSnapshot）与「装配」（行次、金额、归因、
coverage、来源引用）分家：本模块只吃已取好的数据，不 import ORM 模型。
生产由 SnapshotTraceSource 喂真快照原料，测试用 DictTraceSource 直接喂字典，
两个适配器实现同一个取数口（TraceDataSource）。
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Protocol

from account_codes import (
    ASSET_DISPOSAL_GAINS, INCOME_TAX_EXPENSE, INVENTORY_GOODS, MAIN_BUSINESS_COST,
    MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME,
    OTHER_BUSINESS_INCOME, OTHER_PAYABLES, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR,
    RETAINED_EARNINGS, TAX_LATE_FEE_EXPENSE, TAXES_AND_SURCHARGES_EXPENSE,
)
from domain.ledger_sign import signed_aml_amount, signed_by_side
from enums import ReportSourceKind
from knowledge import report_rows
from knowledge.report_rows import row_data_keys
from operation_result import EntityType
from reports.dsl import Formula
from reports.definitions.balance_sheet import BALANCE_SHEET, TAX_PAYABLE_FIELD
from services.report_contract import format_amount
from services.report_labels import source_type_label
from source_ref import SourceRef, source_gap
from utils import _d, Q2
from utils.price import MONEY_TOLERANCE


# 组成项字典的唯一字段集合：装配口产出的每个组成项都恰好是这些键，
# source_gap 是可选的显式缺口说明；规则归档（tax_rule_ids/gap_reason）在装配之后追加。
COMPONENT_FIELDS = frozenset(
    {'label', 'amount', 'period', 'account_code', 'rule_ids', 'sources', 'note'})
COMPONENT_OPTIONAL_FIELDS = frozenset({'source_gap'})


@dataclass(frozen=True)
class AmlLine:
    """装配需要的凭证行原料；由取数层（真快照或字典适配器）提供。"""
    id: int
    debit: Decimal
    credit: Decimal
    account_code: str
    account_name: str
    account_type: str | None
    move_id: int
    move_date: str | None
    move_name: str | None
    source_type: str | None = None
    source_id: int | None = None


def account_move_source_ref(move_id) -> SourceRef:
    """凭证来源引用：类型取 enums 报表族成员，标识是 AccountMove 主键。"""
    return SourceRef.report(ReportSourceKind.ACCOUNT_MOVE, move_id)


@dataclass(frozen=True)
class InvoiceFact:
    """下钻到发票的票面原料；销项（收入行）与进项（费用行）共用。

    counterparty_name 由取数层按方向取定：销项=buyer_name、进项=seller_name，
    票面 counterparty_name 只作兜底（销项时它是我方抬头，不能默认展示）。
    金额保持票面符号：红字票为负，直接参与行金额对账。
    """
    invoice_id: int
    invoice_no: str
    direction: str
    invoice_type: str
    amount_without_tax: Decimal
    tax_amount: Decimal
    amount_with_tax: Decimal
    tax_rate: str | None = None
    issue_date: str | None = None
    business_date: str | None = None
    counterparty_name: str = ''
    counterparty_role: str = ''
    counterparty_master_name: str | None = None
    is_red: bool = False
    change_type: str | None = None
    change_date: str | None = None
    booked_date: str | None = None
    first_item_name: str | None = None
    first_item_quantity: str | None = None
    first_item_unit_price: str | None = None
    item_count: int = 0
    covered_aml_ids: tuple = ()


@dataclass(frozen=True)
class ExpenseLineFact:
    """费用行按分类分组的原料：已定号凭证行、费用单分类与费用票。"""
    aml: AmlLine
    amount: Decimal
    expense_id: int | None = None
    category: str | None = None
    expense_description: str | None = None
    invoices: tuple = ()


def account_move_source(*, move_id, amount, move_date, move_name) -> dict:
    """凭证来源引用字典；period 只留日期部分。"""
    period = str(move_date)[:10] if move_date else None
    return account_move_source_ref(move_id).to_dict(
        verification='system_query', amount=format_amount(amount),
        period=period, note=move_name,
    )


def group_components(lines, side: str, group_by_source: bool = False) -> list[dict]:
    """按科目（或科目+来源）分组凭证行，side=debit/credit 表示余额方向。"""
    groups = {}
    for line in lines:
        amount = signed_by_side(line.debit, line.credit, side)
        key = (line.account_code, line.account_name, line.source_type if group_by_source else '')
        label = line.account_name
        if group_by_source and line.source_type:
            label = f'{line.account_name}（{line.source_type}）'
        group = groups.setdefault(key, {'label': label, 'account_code': line.account_code,
                                        'amount': Decimal('0'), 'sources': [], 'dates': []})
        group['amount'] += amount
        group['dates'].append(line.move_date)
        group['sources'].append(account_move_source(
            move_id=line.move_id, amount=amount, move_date=line.move_date,
            move_name=line.move_name,
        ))
    components = []
    for group in groups.values():
        if group['amount'] == 0:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max(group['dates']) if group['dates'] else None,
            'account_code': group['account_code'],
            'rule_ids': [], 'sources': group['sources'], 'note': '',
        })
    return components


def group_amounts(amounts: dict, lines_by_id: dict) -> list[dict]:
    """按科目汇总已定号的凭证行金额；调用方负责金额方向，结果按科目编码排序。"""
    groups = {}
    for aml_id, amount in amounts.items():
        if amount == 0 or aml_id not in lines_by_id:
            continue
        line = lines_by_id[aml_id]
        group = groups.setdefault(line.account_code, {
            'label': line.account_name, 'account_code': line.account_code,
            'amount': Decimal('0'), 'sources': [], 'dates': [],
        })
        group['amount'] += amount
        group['dates'].append(line.move_date)
        group['sources'].append(account_move_source(
            move_id=line.move_id, amount=amount, move_date=line.move_date,
            move_name=line.move_name,
        ))
    components = []
    for group in sorted(groups.values(), key=lambda item: item['account_code']):
        if group['amount'] == 0:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max(group['dates']) if group['dates'] else None,
            'account_code': group['account_code'],
            'rule_ids': [], 'sources': group['sources'], 'note': '',
        })
    return components


def merge_amounts(target: dict, source: dict):
    """同一目标里合并多个口径的凭证行金额。"""
    for aml_id, amount in source.items():
        target[aml_id] += amount


def scale_amounts(amounts: dict, scale: Decimal, expected: Decimal) -> dict:
    """把一个字段的金额按字段真值定号；只分配四舍五入尾差，不跨字段凑平。"""
    scaled = {aml_id: (amount * scale).quantize(Q2, rounding=ROUND_HALF_UP) for aml_id, amount in amounts.items()}
    residual = expected.quantize(Q2, rounding=ROUND_HALF_UP) - sum(scaled.values(), Decimal('0'))
    if residual and scaled:
        target = max(scaled, key=lambda aml_id: abs(scaled[aml_id]))
        scaled[target] += residual
    return scaled


def adjustment_component(label: str, amount: Decimal, account_code: str = '') -> dict:
    """期初或报表回退来源：有金额但没有逐笔凭证，单列并落来源缺口，不编造可回查的链接。"""
    return {
        'label': f'{label}（期初/回退）', 'amount': format_amount(amount),
        'period': None, 'account_code': account_code, 'rule_ids': [],
        'sources': [],
        'source_gap': source_gap('期初余额或报表回退来源，没有逐笔凭证可回查'),
        'note': '报表取数来自期初余额或回退来源，没有逐笔凭证',
    }


def resolve_coverage_status(row_amount, components, difference) -> str:
    """来源完整度：没有组成项时永远是 unknown，不能把整行差额伪装成 partial。"""
    if row_amount is None or not components:
        return 'unknown'
    return 'complete' if difference == 0 else 'partial'


def trace_balance(row_amount, components):
    """行金额与组成项的对账：返回 (未解释差额, coverage 状态)。

    组成项齐全时未解释差额为 0；缺组成项或金额未知时如实暴露，
    不把未知当作 0 凑平。
    """
    component_total = sum(
        (_d(item['amount']) for item in components if item.get('amount') is not None),
        Decimal('0'))
    difference = None if row_amount is None else (row_amount - component_total).quantize(Q2, rounding=ROUND_HALF_UP)
    return difference, resolve_coverage_status(row_amount, components, difference)


def _component_key(component: dict) -> tuple:
    return (str(component.get('account_code') or ''), str(component.get('label') or ''))


def _component_side_amount(component, components: list[dict], side_total):
    """读取一侧组成项金额；只有“该侧没有组成项且总额明确为0”才按 0 处理。"""
    if component and component.get('amount') is not None:
        return _d(str(component['amount']))
    if not components and side_total is not None and side_total == 0:
        return Decimal('0')
    return None


def component_change_rows(current: list[dict], prior: list[dict], current_total,
                          prior_total) -> list[dict]:
    """按科目+名称对齐两侧组成项；未列示且总额非0时保持 None，不把未知当作 0。"""
    current_map = {_component_key(item): item for item in current or []}
    prior_map = {_component_key(item): item for item in prior or []}
    rows = []
    for key in sorted(set(current_map) | set(prior_map)):
        now, old = current_map.get(key), prior_map.get(key)
        item = now or old
        now_amount = _component_side_amount(now, current or [], current_total)
        old_amount = _component_side_amount(old, prior or [], prior_total)
        change = ((now_amount - old_amount).quantize(Q2, rounding=ROUND_HALF_UP)
                  if now_amount is not None and old_amount is not None else None)
        rows.append({
            'label': item.get('label') or '',
            'account_code': item.get('account_code') or '',
            'current_amount': format_amount(now_amount),
            'prior_amount': format_amount(old_amount),
            'change_amount': format_amount(change),
        })
    return rows


def component_attribution(changes: list[dict], change_amount) -> dict:
    """组成项变化只做加总核对，不把未知当 0，也不自动生成业务结论。"""
    if not changes:
        return {
            'component_change_total': None,
            'unexplained_change': None,
            'attribution_status': 'pending',
            'attribution_note': '变化归因待补充：本行没有逐笔组成项，无法说明变化由哪些业务造成。',
        }
    missing = [item for item in changes if item['change_amount'] is None]
    if missing:
        return {
            'component_change_total': None,
            'unexplained_change': None,
            'attribution_status': 'pending',
            'attribution_note': f'变化归因待补充：{len(missing)} 个组成项只有一侧金额，不能当作 0。',
        }
    total = sum((_d(item['change_amount']) for item in changes), Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP)
    if change_amount is None:
        return {
            'component_change_total': format_amount(total),
            'unexplained_change': None,
            'attribution_status': 'available',
            'attribution_note': '组成项变化已列出；本行对比金额未知，未解释变化不能计算，不当作 0。',
        }
    unexplained = (change_amount - total).quantize(Q2, rounding=ROUND_HALF_UP)
    return {
        'component_change_total': format_amount(total),
        'unexplained_change': format_amount(unexplained),
        'attribution_status': 'available',
        'attribution_note': ('组成项变化与总额变化一致。' if unexplained == 0 else
                             '组成项变化已列出；未解释变化单列，不自动凑平。'),
    }


def trace_source_summary(components: list[dict], source_links: list[dict]) -> str:
    """抽屉默认摘要的一行来源；只复述已有来源，不推断缺失项。"""
    if source_links:
        first = source_links[0]
        note = ' '.join(str(first.get('note') or source_type_label(first.get('source_type'))).split())
        suffix = f' 等 {len(source_links)} 条' if len(source_links) > 1 else ''
        return f'行级来源：{note}{suffix}'
    if not components:
        return '无逐笔来源'
    first = components[0]
    text = f"{first.get('label') or '组成项'} {first.get('amount')}"
    sources = first.get('sources') or []
    if sources:
        note = ' '.join(str(sources[0].get('note')
                            or source_type_label(sources[0].get('source_type'))).split())
        if note:
            text += f'（{note}）'
    if len(components) > 1:
        text += f' 等 {len(components)} 项'
    return text


def collect_unknowns(report: dict, row: dict, difference, row_amount=None) -> list[dict]:
    """行级未解释事项：金额未知、预检命中与组成项差额，不把未知当作 0。"""
    issues = []
    name = str(row.get('name') or '')
    if row_amount is None:
        issues.append({'code': 'amount_unknown', 'item': name, 'amount': None,
                       'message': '报表行金额未知，不能当作0解释'})
    for issue in (report.get('precheck') or {}).get('issues', []):
        item = str(issue.get('item') or '')
        if name and (name in item or item in name):
            issues.append(issue)
    if difference is not None and difference != 0:
        issues.append({'code': 'unexplained_balance', 'item': name,
                       'amount': format_amount(difference),
                       'message': '组成项与报表金额仍有差额，需核对未解释来源，不能自动凑平'})
    return issues


def pl_fallback_components(revenue_lines, expense_lines) -> list[dict]:
    """未月结时当期净利润的组成项：收入取贷方，成本费用取借方并转负。"""
    components = group_components(revenue_lines, 'credit')
    for item in group_components(expense_lines, 'debit'):
        item = dict(item)
        item['amount'] = format_amount(-_d(item['amount']))
        for source in item['sources']:
            source['amount'] = format_amount(-_d(source['amount']))
        components.append(item)
    return components


# ═══════════════════════════════════════════════════════════
# 取数口：装配消费的原料与协议
# ═══════════════════════════════════════════════════════════

@dataclass(frozen=True)
class StockFact:
    """库存流水按商品聚合的原料。"""
    product_id: int
    quantity: Decimal
    value: Decimal


@dataclass(frozen=True)
class OpeningFacts:
    """期初余额原料：金额、日期与期初记录标识；金额为 0 时不提供。"""
    amount: Decimal
    date: str | None
    ref_id: int | None


@dataclass(frozen=True)
class TaxPayableFacts:
    """应交税费明细的凭证行分组：销项侧、进项侧、附加税、所得税。"""
    vat_credit_lines: tuple
    vat_debit_lines: tuple
    surcharge_lines: tuple
    income_tax_lines: tuple


@dataclass(frozen=True)
class PlFallbackLines:
    """未月结当期净利润的原料：收入行与成本费用行。"""
    revenue_lines: tuple
    expense_lines: tuple


@dataclass(frozen=True)
class FlowEntry:
    """现金流水的原料：来源引用载荷 + 定号要素。"""
    code: str
    kind: str            # CF_BANK_GROUP / CF_CASH_GROUP
    ref_payload: dict    # SourceRef 载荷，来源引用装配从这里重建
    txn_type: str        # 'inflow' | 'outflow'
    amount: Decimal      # 流水原始金额（正数），方向由 txn_type 决定
    date: str | None
    description: str | None


@dataclass(frozen=True)
class CashFlowFacts:
    """现金流量表生成的原料：期初余额与流水条目。"""
    opening_balance: Decimal
    flow_entries: tuple


@dataclass(frozen=True)
class NonOperatingEntry:
    """营业外分类行的原料；由取数层从分类结果转换。

    status 是装配用的三方归类：CLASSIFIED 记到凭证来源，UNCLASSIFIED
    落“来源待确认”并把 reason 写进备注，KNOWN_OTHER 归待确认但不写备注。
    """
    CLASSIFIED = 'classified'
    UNCLASSIFIED = 'unclassified'
    KNOWN_OTHER = 'known_other'

    code: str
    amount: Decimal
    move_id: int
    move_name: str | None
    move_date: object | None = None
    source_type: str | None = None
    source_id: int | None = None
    status: str = KNOWN_OTHER
    reason: str = ''
    advance_id: int | None = None
    advance_no: str | None = None
    advancer_name: str | None = None
    advance_description: str = ''


class TraceDataSource(Protocol):
    """取数口：装配只从这里拿原料，不接触 Session/LedgerSnapshot。

    生产实现是 report_trace.SnapshotTraceSource（真快照），测试实现是
    DictTraceSource（字典）。方法返回的都是本模块的原料数据类。
    """

    def ledger_lines(self, aml_ids) -> dict:
        """按凭证行 id 批量取原料；缺行不出现。"""
        ...

    def bs_engine_trace(self) -> dict:
        """报表引擎按字段回溯的结果：字段键 → {value, contributions}。"""
        ...

    def stock_facts(self) -> list[StockFact]:
        """库存流水按商品聚合。"""
        ...

    def opening_facts(self, key: str) -> OpeningFacts | None:
        """期初余额字段；没有期初或金额为 0 时返回 None。"""
        ...

    def pnl_key_amounts(self, key: str, start, end) -> dict:
        """利润表取数键的凭证行定号金额（含口径回退）；{aml_id: Decimal}。"""
        ...

    def non_operating_lines(self, start, end) -> list:
        """营业外分类行原料。"""
        ...

    def income_tax_expense_lines(self, start, end) -> list:
        """所得税费用科目的凭证行。"""
        ...

    def cf_statement(self, codes, start, end) -> "CashFlowFacts":
        """现金流量表生成结果：期初余额与 wanted 项目代码内的流水条目。"""
        ...

    def other_payable_lines(self) -> list:
        """其他应付款科目的凭证行。"""
        ...

    def inventory_lines(self) -> list:
        """存货口径科目的凭证行；没有任何行时返回空。"""
        ...

    def tax_payable_facts(self) -> TaxPayableFacts:
        """应交税费明细科目分组的凭证行。"""
        ...

    def retained_year_lines(self) -> list:
        """本年利润/利润分配/留存收益科目的凭证行。"""
        ...

    def pl_fallback_lines(self) -> PlFallbackLines:
        """未月结当期净利润的损益凭证行。"""
        ...

    def cumulative_lines(self, codes, *, prefix: bool = False) -> list:
        """按科目范围取年初至今的凭证行（累计口径，含期初结转）。"""
        ...

    def period_lines(self, codes, start, end, *, prefix: bool = False) -> list:
        """按科目范围取指定属期的凭证行（损益口径，不含期初结转）。"""
        ...

    def revenue_invoice_facts(self, start, end) -> list:
        """收入行下钻到发票的原料：销项票票面与其覆盖的凭证行。"""
        ...

    def expense_line_facts(self, key: str, start, end) -> list:
        """费用行按分类分组的原料：已定号凭证行、费用单分类与费用票。"""
        ...


def _as_line(item) -> AmlLine:
    """字典/数据类统一收成 AmlLine；金额字符串归一成 Decimal。"""
    if isinstance(item, AmlLine):
        return item
    data = dict(item)
    data['debit'] = _d(data['debit'])
    data['credit'] = _d(data['credit'])
    return AmlLine(**data)


def _as_entry(item, cls, amount_field='amount'):
    """字典/数据类统一收成原料数据类；金额字符串归一成 Decimal。"""
    if isinstance(item, cls):
        return item
    data = dict(item)
    data[amount_field] = _d(data[amount_field])
    return cls(**data)


def _as_invoice_fact(item) -> InvoiceFact:
    """字典/数据类统一收成发票原料；三个金额字段归一成 Decimal。"""
    if isinstance(item, InvoiceFact):
        return item
    data = dict(item)
    for field in ('amount_without_tax', 'tax_amount', 'amount_with_tax'):
        data[field] = _d(data[field])
    data['covered_aml_ids'] = tuple(data.get('covered_aml_ids') or ())
    data['invoices'] = ()
    return InvoiceFact(**data)


def _as_expense_line_fact(item) -> ExpenseLineFact:
    """字典/数据类统一收成费用行原料；嵌套凭证行与费用票一并转换。"""
    if isinstance(item, ExpenseLineFact):
        return item
    data = dict(item)
    data['aml'] = _as_line(data['aml'])
    data['amount'] = _d(data['amount'])
    data['invoices'] = tuple(_as_invoice_fact(inv) for inv in data.get('invoices') or ())
    return ExpenseLineFact(**data)


class DictTraceSource:
    """测试适配器：用字典/数据类直接喂装配原料，不建数据库。

    与生产适配器实现同一个取数口；未提供的原料一律为空，
    装配按“没有可列示组成项”处理。
    """

    def __init__(self, *, lines_by_id=None, bs_engine_trace=None, stock_facts=(),
                 opening_facts=None, pnl_amounts=None, non_operating_entries=(),
                 income_tax_expense_lines=(), other_payable_lines=(),
                 inventory_lines=(), tax_payable_facts=None, retained_year_lines=(),
                 pl_fallback_lines=None, cf_facts=None, revenue_invoice_facts=(),
                 expense_line_facts=None):
        self._lines_by_id = {int(k): _as_line(v) for k, v in (lines_by_id or {}).items()}
        self._bs_engine_trace = bs_engine_trace or {}
        self._stock_facts = tuple(stock_facts)
        self._opening_facts = opening_facts or {}
        self._pnl_amounts = pnl_amounts or {}
        self._non_operating_entries = tuple(
            _as_entry(item, NonOperatingEntry) for item in non_operating_entries)
        self._income_tax_expense_lines = tuple(
            _as_line(item) for item in income_tax_expense_lines)
        self._other_payable_lines = tuple(_as_line(item) for item in other_payable_lines)
        self._inventory_lines = tuple(_as_line(item) for item in inventory_lines)
        if tax_payable_facts is None:
            tax_payable_facts = TaxPayableFacts((), (), (), ())
        self._tax_payable_facts = tax_payable_facts
        self._retained_year_lines = tuple(_as_line(item) for item in retained_year_lines)
        if pl_fallback_lines is None:
            pl_fallback_lines = PlFallbackLines((), ())
        self._pl_fallback_lines = pl_fallback_lines
        self._cf_facts = cf_facts
        self._revenue_invoice_facts = tuple(
            _as_invoice_fact(item) for item in revenue_invoice_facts)
        self._expense_line_facts = {
            key: [_as_expense_line_fact(item) for item in items]
            for key, items in (expense_line_facts or {}).items()
        }

    def ledger_lines(self, aml_ids) -> dict:
        return {aml_id: self._lines_by_id[aml_id] for aml_id in aml_ids
                if aml_id in self._lines_by_id}

    def bs_engine_trace(self) -> dict:
        return self._bs_engine_trace

    def stock_facts(self) -> list[StockFact]:
        return list(self._stock_facts)

    def opening_facts(self, key: str) -> OpeningFacts | None:
        item = self._opening_facts.get(key)
        if item is None:
            return None
        return item if isinstance(item, OpeningFacts) else _as_entry(item, OpeningFacts)

    def pnl_key_amounts(self, key: str, start, end) -> dict:
        return dict(self._pnl_amounts.get(key, {}))

    def non_operating_lines(self, start, end) -> list:
        return list(self._non_operating_entries)

    def income_tax_expense_lines(self, start, end) -> list:
        return list(self._income_tax_expense_lines)

    def cf_statement(self, codes, start, end) -> CashFlowFacts:
        facts = self._cf_facts
        if facts is None:
            return CashFlowFacts(opening_balance=Decimal('0'), flow_entries=())
        if not isinstance(facts, CashFlowFacts):
            facts = CashFlowFacts(
                opening_balance=_d(facts['opening_balance']),
                flow_entries=tuple(
                    _as_entry(item, FlowEntry) for item in facts['flow_entries']))
        return facts

    def other_payable_lines(self) -> list:
        return list(self._other_payable_lines)

    def inventory_lines(self) -> list:
        return list(self._inventory_lines)

    def tax_payable_facts(self) -> TaxPayableFacts:
        return self._tax_payable_facts

    def retained_year_lines(self) -> list:
        return list(self._retained_year_lines)

    def pl_fallback_lines(self) -> PlFallbackLines:
        return self._pl_fallback_lines

    def revenue_invoice_facts(self, start, end) -> list:
        return list(self._revenue_invoice_facts)

    def expense_line_facts(self, key: str, start, end) -> list:
        return list(self._expense_line_facts.get(key, ()))


# ═══════════════════════════════════════════════════════════
# 资产负债表装配策略
# ═══════════════════════════════════════════════════════════

BALANCE_SHEET_FIELDS = {field.key: field for field in BALANCE_SHEET}


def balance_sheet_leaf_keys(key: str, seen=None) -> list[str]:
    """把合计字段展开到叶子字段，避免父子字段重复引用同一批凭证。"""
    field = BALANCE_SHEET_FIELDS.get(key)
    if field is None:
        return [key]
    seen = set() if seen is None else set(seen)
    if key in seen:
        return [key]
    seen.add(key)
    if field.source.formula == Formula.SUM_FIELDS and field.transform is None:
        leaves = []
        for dep in field.source.deps:
            leaves.extend(balance_sheet_leaf_keys(dep, seen))
        return leaves
    return [key]


def balance_sheet_field_label(key: str) -> str:
    field = BALANCE_SHEET_FIELDS.get(key)
    return field.label if field and field.label else key


def stock_components(facts) -> list[dict]:
    """库存流水按商品汇总的组成项。"""
    components = []
    for fact in facts:
        if fact.quantity <= 0 or fact.value == 0:
            continue
        components.append({
            'label': f'库存商品 #{fact.product_id}', 'amount': format_amount(fact.value),
            'period': None, 'account_code': INVENTORY_GOODS, 'rule_ids': [],
            # 汇总口径落在商品上，标识就是 Product 主键；标成业务事实会查不回原表（#210）
            'sources': [SourceRef.document(EntityType.PRODUCT, fact.product_id).to_dict(
                        verification='system_query', amount=format_amount(fact.value),
                        period=None, note='库存流水按商品汇总')],
            'note': '无正式库存科目凭证时的库存流水来源',
        })
    return components


def opening_component(opening: OpeningFacts, label: str) -> dict:
    """期初余额组成项：有金额但没有逐笔凭证，来源指向期初记录。"""
    return {
        'label': label, 'amount': format_amount(opening.amount),
        'period': opening.date,
        'account_code': '', 'rule_ids': [],
        'sources': [SourceRef.document(EntityType.OPENING_BALANCE, opening.ref_id).to_dict(
                    verification='system_query', amount=format_amount(opening.amount),
                    period=opening.date, note='期初余额')],
        'note': '期初余额，无凭证来源',
    }


def assemble_balance_sheet(source: TraceDataSource, statement: str, line_no,
                           column: str) -> list[dict]:
    """资产负债表通用组成项：引擎 values + contributions → 凭证行按科目分组。"""
    engine_trace = source.bs_engine_trace()
    row_keys = row_data_keys(statement, line_no)
    leaves = []
    for key in row_keys:
        for leaf in balance_sheet_leaf_keys(key):
            if leaf not in leaves:
                leaves.append(leaf)

    per_leaf = []
    for leaf in leaves:
        entry = engine_trace.get(leaf)
        if not entry:
            continue
        value = _d(str(entry.get('value')))
        if leaf == 'accumulated_depreciation' and leaf in row_keys:
            # 报表把累计折旧作减项按正数列示；经由合计行展开时保持净值口径的负号。
            value = abs(value)
        if value == 0:
            continue
        aml_ids = [item.get('aml_id') for item in entry.get('contributions') or []
                   if item.get('aml_id') is not None]
        per_leaf.append((leaf, value, aml_ids))

    lines_by_id = source.ledger_lines(
        [aml_id for _leaf, _value, ids in per_leaf for aml_id in ids])
    amounts = defaultdict(Decimal)
    adjustments = []
    for leaf, value, aml_ids in per_leaf:
        field_amounts = {}
        raw = Decimal('0')
        for aml_id in aml_ids:
            line = lines_by_id.get(aml_id)
            if line is None:
                continue
            amount = signed_aml_amount(line.debit, line.credit, line.account_type)
            field_amounts[aml_id] = amount
            raw += amount
        if not field_amounts or raw == 0:
            if leaf == 'inventory':
                stock = stock_components(source.stock_facts())
                if stock:
                    adjustments.extend(stock)
                    continue
            field = BALANCE_SHEET_FIELDS.get(leaf)
            account_code = field.source.codes[0] if field and field.source.codes else ''
            adjustments.append(adjustment_component(
                balance_sheet_field_label(leaf), value, account_code))
            continue
        gap = (raw - value).quantize(Q2, rounding=ROUND_HALF_UP)
        # 只兜四舍五入尾差；超过分位的口径差按原样展示，不按比例虚构金额。
        if abs(gap) <= MONEY_TOLERANCE:
            scale = Decimal('1') if gap == 0 else value / raw
            for aml_id, amount in scale_amounts(field_amounts, scale, value).items():
                amounts[aml_id] += amount
        else:
            for aml_id, amount in field_amounts.items():
                amounts[aml_id] += amount

    return group_amounts(amounts, lines_by_id) + adjustments


def assemble_other_payable(source: TraceDataSource, start, end) -> list[dict]:
    """其他应付款：贷方余额按科目+来源分组。"""
    return group_components(source.other_payable_lines(), 'credit', group_by_source=True)

def assemble_inventory(source: TraceDataSource, start, end) -> list[dict]:
    """存货：正式科目凭证优先，没有凭证行时回退库存流水，仍为空挂期初存货。"""
    lines = source.inventory_lines()
    if lines:
        components = group_components(lines, 'debit')
    else:
        components = stock_components(source.stock_facts())
    if not components:
        opening = source.opening_facts('inventory_value_l1')
        if opening is not None:
            components.append(opening_component(opening, '期初存货'))
    return components


def assemble_tax_payable(source: TraceDataSource, start, end) -> list[dict]:
    """应交税费：增值税净额非 0 才列增值税组，附加税与所得税按科目分组。"""
    facts = source.tax_payable_facts()
    vat_credit = sum((signed_by_side(line.debit, line.credit, 'credit')
                      for line in facts.vat_credit_lines), Decimal('0'))
    vat_debit = sum((signed_by_side(line.debit, line.credit, 'debit')
                     for line in facts.vat_debit_lines), Decimal('0'))
    components = []
    if vat_credit - vat_debit != 0:
        components.extend(group_components(
            list(facts.vat_credit_lines) + list(facts.vat_debit_lines), 'credit'))
    components.extend(group_components(facts.surcharge_lines, 'credit'))
    components.extend(group_components(facts.income_tax_lines, 'credit'))
    return components


def assemble_retained(source: TraceDataSource, start, end) -> list[dict]:
    """未分配利润：期初留存 + 本年结转凭证；本年利润为 0 时拆当期损益。"""
    components = []
    opening = source.opening_facts('retained_earnings_l1')
    if opening is not None:
        components.append(opening_component(opening, '期初留存收益'))
    year_lines = source.retained_year_lines()
    current_year_profit = sum((signed_by_side(line.debit, line.credit, 'credit')
                               for line in year_lines), Decimal('0'))
    components.extend(group_components(year_lines, 'credit'))
    if current_year_profit == 0:
        fallback = source.pl_fallback_lines()
        components.extend(pl_fallback_components(fallback.revenue_lines, fallback.expense_lines))
    return components


# ═══════════════════════════════════════════════════════════
# 利润表装配策略
# ═══════════════════════════════════════════════════════════

# 利润计算行由哪些取数键合成；子键金额按 IS_PROFIT_SIGNS 定号。
IS_COMPOSITE_KEYS = {
    'operating_profit': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                         'selling_expenses', 'administrative_expenses', 'financial_expenses'),
    'gross_profit_total': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                           'selling_expenses', 'administrative_expenses', 'financial_expenses',
                           'non_operating_income', 'non_operating_expense'),
    'net_profit': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                   'selling_expenses', 'administrative_expenses', 'financial_expenses',
                   'non_operating_income', 'non_operating_expense', 'income_tax_expense'),
}
# 计算利润行时，成本和费用要从收入中减去；单行报表仍按正数展示发生额。
IS_PROFIT_SIGNS = {
    'revenue': 1, 'cost_of_goods_sold': -1, 'tax_surcharges': -1,
    'selling_expenses': -1, 'administrative_expenses': -1, 'financial_expenses': -1,
    'non_operating_income': 1, 'non_operating_expense': -1, 'income_tax_expense': -1,
}


def assemble_income_statement(source: TraceDataSource, statement: str, line_no,
                              row_amount, start, end) -> list[dict]:
    """利润表通用组成项：取数键定号合并后按科目分组，单行只兜分位尾差。"""
    keys = row_data_keys(statement, line_no)
    simple = []
    for key in keys:
        expanded = IS_COMPOSITE_KEYS.get(key, (key,))
        for child in expanded:
            if child not in simple:
                simple.append(child)

    amounts = defaultdict(Decimal)
    composite = len(simple) > 1
    for key in simple:
        key_amounts = source.pnl_key_amounts(key, start, end)
        if not key_amounts:
            continue
        if composite:
            sign = Decimal(str(IS_PROFIT_SIGNS.get(key, 1)))
            key_amounts = {aml_id: amount * sign for aml_id, amount in key_amounts.items()}
        elif row_amount is not None and row_amount != 0:
            raw = sum(key_amounts.values(), Decimal('0'))
            if raw:
                gap = (raw - row_amount).quantize(Q2, rounding=ROUND_HALF_UP)
                # 只兜四舍五入尾差；超过分位的口径差按原样展示，
                # 覆盖率标 partial 并给出未解释差额，不按比例虚构金额。
                if abs(gap) <= MONEY_TOLERANCE:
                    key_amounts = scale_amounts(key_amounts, row_amount / raw, row_amount)
        merge_amounts(amounts, key_amounts)
    return group_amounts(amounts, source.ledger_lines(sorted(amounts)))


# ═══════════════════════════════════════════════════════════
# 下钻到发票与费用分类：收入行解到发票、费用行按分类分组、
# 营业成本行明确「凭证行/结转来源」不假装已拆构成。
# ═══════════════════════════════════════════════════════════

def invoice_label(fact: InvoiceFact) -> str:
    """发票条目标题：票号加对方名称，红字票在标题标注红冲。"""
    title = f"发票 {fact.invoice_no}（{fact.counterparty_name}）"
    return f'【红冲】{title}' if fact.is_red else title


def invoice_item_note(fact: InvoiceFact) -> str:
    """发票内容摘要：首行商品加数量，多行票补「等 N 项」；N 是票面行数。"""
    if not fact.first_item_name:
        return ''
    text = f'{fact.first_item_name} × {fact.first_item_quantity}'
    if fact.item_count > 1:
        text += f' 等 {fact.item_count} 项'
    return text


def invoice_source_ref(fact: InvoiceFact) -> dict:
    """发票来源引用：单据族 Invoice 主键；票面字段逐项独立命名，供前端按列排。"""
    return SourceRef.document(EntityType.INVOICE, fact.invoice_id).to_dict(
        verification='system_query',
        amount=format_amount(fact.amount_with_tax),
        period=fact.issue_date,
        note=invoice_item_note(fact),
        invoice_no=fact.invoice_no,
        invoice_type=fact.invoice_type,
        direction=fact.direction,
        counterparty_name=fact.counterparty_name,
        counterparty_role=fact.counterparty_role,
        counterparty_master_name=fact.counterparty_master_name,
        amount_without_tax=format_amount(fact.amount_without_tax),
        tax_amount=format_amount(fact.tax_amount),
        tax_rate=fact.tax_rate,
        issue_date=fact.issue_date,
        business_date=fact.business_date,
        item_count=fact.item_count,
        first_item_name=fact.first_item_name,
        first_item_quantity=fact.first_item_quantity,
        first_item_unit_price=fact.first_item_unit_price,
        is_red=fact.is_red,
        change_type=fact.change_type,
        change_date=fact.change_date,
        booked_date=fact.booked_date,
    )


def invoice_component(fact: InvoiceFact) -> dict:
    """一张发票一条组成项：金额取票面不含税额（与收入行同口径，红字票为负）。"""
    return {
        'label': invoice_label(fact),
        'amount': format_amount(fact.amount_without_tax),
        'period': fact.issue_date,
        'account_code': '',
        'rule_ids': [],
        'sources': [invoice_source_ref(fact)],
        'note': invoice_item_note(fact),
    }


def assemble_revenue_invoices(source: TraceDataSource, start, end) -> list[dict]:
    """营业收入行：每张形成收入的销项发票一条组成项，条目数与发票台账一致。

    发票金额用票面不含税额；覆盖不到发票的凭证行（现金收款、无票收入）
    按凭证单列，金额如实进对账，不把票面金额凑到行金额上。
    """
    facts = source.revenue_invoice_facts(start, end)
    key_amounts = source.pnl_key_amounts('revenue', start, end)
    covered = {aml_id for fact in facts for aml_id in fact.covered_aml_ids}
    rest = {aml_id: amount for aml_id, amount in key_amounts.items()
            if aml_id not in covered}
    components = [invoice_component(fact) for fact in facts]
    if rest:
        for item in group_amounts(rest, source.ledger_lines(sorted(rest))):
            item['note'] = '未关联到发票的凭证行'
            components.append(item)
    return components


def _expense_category_assembly(key: str):
    """费用行按 Expense.category 分组：组内金额之和等于该组行金额，组间不重复。

    每条凭证行恰好归入一组（有费用单的按分类，没有的落「未挂费用单」），
    费用单关联的进项票以票面明细挂在组来源上。
    """

    def assembly(source: TraceDataSource, start, end) -> list[dict]:
        facts = source.expense_line_facts(key, start, end)
        groups = {}
        for fact in facts:
            if fact.category:
                group_key, label = ('category', fact.category), fact.category
            else:
                group_key, label = ('voucher',), '未挂费用单（凭证行）'
            group = groups.setdefault(group_key, {
                'label': label, 'account_code': fact.aml.account_code,
                'amount': Decimal('0'), 'sources': [], 'dates': [],
                'gap': '',
            })
            group['amount'] += fact.amount
            group['dates'].append(fact.aml.move_date)
            group['sources'].append(account_move_source(
                move_id=fact.aml.move_id, amount=fact.amount,
                move_date=fact.aml.move_date, move_name=fact.aml.move_name))
            for invoice in fact.invoices:
                group['sources'].append(invoice_source_ref(invoice))
            if (fact.aml.source_type == EntityType.EXPENSE.value
                    and not fact.expense_id and not group['gap']):
                group['gap'] = '费用凭证行没有费用单标识，查不回原费用单'
        components = []
        for group in groups.values():
            if group['amount'] == 0 and not group['sources']:
                continue
            item = {
                'label': group['label'],
                'amount': format_amount(group['amount']),
                'period': max((d[:10] for d in group['dates'] if d), default=None),
                'account_code': group['account_code'],
                'rule_ids': [], 'sources': group['sources'], 'note': '',
            }
            if group['gap']:
                item['source_gap'] = source_gap(group['gap'])
            components.append(item)
        return components

    assembly.__name__ = f'assemble_expense_categories_{key}'
    return assembly


COST_VOUCHER_NOTE = ('凭证行/结转来源；销售出库结转的成本没有材料与人工维度拆分'
                     '（构成缺口已登记 #224）')


def assemble_cost_vouchers(source: TraceDataSource, start, end) -> list[dict]:
    """营业成本行：凭证行/结转来源呈现，明确标注无材料与人工维度，防止误读为已拆构成。"""
    amounts = source.pnl_key_amounts('cost_of_goods_sold', start, end)
    components = group_amounts(amounts, source.ledger_lines(sorted(amounts)))
    for item in components:
        item['note'] = COST_VOUCHER_NOTE
    return components


def assemble_income_tax_expense(source: TraceDataSource, start, end) -> list[dict]:
    """所得税费用：借方发生额按科目+来源分组。"""
    return group_components(source.income_tax_expense_lines(start, end), 'debit',
                            group_by_source=True)


def assemble_non_operating(source: TraceDataSource, start, end) -> list[dict]:
    """营业外支出：6701/6711 按科目分组，冲红行以负数保留在组成项里。"""
    groups = {}
    for line in source.non_operating_lines(start, end):
        label = '营业外支出—税收滞纳金' if line.code == TAX_LATE_FEE_EXPENSE else '营业外支出—其他'
        group = groups.setdefault(line.code, {
            'label': label, 'account_code': line.code, 'amount': Decimal('0'),
            'sources': [], 'dates': [],
        })
        group['amount'] += line.amount
        group['dates'].append(str(line.move_date)[:10] if line.move_date else None)
        group['sources'].append(account_move_source(
            move_id=line.move_id, amount=line.amount,
            move_date=line.move_date, move_name=line.move_name))
    components = []
    for group in groups.values():
        if not group['sources']:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max((item for item in group['dates'] if item), default=None),
            'account_code': group['account_code'], 'rule_ids': [],
            'sources': group['sources'], 'note': '',
        })
    return components


def assemble_tax_late_fee(source: TraceDataSource, start, end) -> list[dict]:
    """税收滞纳金：按个人垫付单/来源分组，保留凭证和业务单据双层来源。

    净额为零的冲红对也会保留组成项，避免“金额为零就看不到来源”。
    """
    groups = {}
    for line in source.non_operating_lines(start, end):
        if line.code != TAX_LATE_FEE_EXPENSE:
            continue
        if line.advance_id:
            key = ('advance', line.advance_id)
            label = f'个人垫付 {line.advance_no}（{line.advancer_name}）'
        elif line.status == NonOperatingEntry.CLASSIFIED:
            key = ('source', line.source_type, line.source_id)
            label = f'凭证来源 {line.source_type}'
        else:
            key = ('unclassified',)
            label = '税收滞纳金来源待确认'
        group = groups.setdefault(key, {
            'label': label, 'amount': Decimal('0'), 'sources': [], 'dates': [],
            'note': '',
        })
        group['amount'] += line.amount
        group['dates'].append(str(line.move_date)[:10] if line.move_date else None)
        group['sources'].append(account_move_source(
            move_id=line.move_id, amount=line.amount,
            move_date=line.move_date, move_name=line.move_name))
        if line.advance_id:
            group['sources'].append(SourceRef.document(EntityType.PERSONAL_ADVANCE, line.advance_id).to_dict(
                verification='system_query', amount=format_amount(line.amount),
                period=str(line.move_date)[:10] if line.move_date else None,
                note=f'{line.advance_no} {line.advancer_name}：{line.advance_description}',
            ))
        if line.status == NonOperatingEntry.UNCLASSIFIED:
            group['note'] = line.reason
    components = []
    for group in groups.values():
        if not group['sources']:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max((item for item in group['dates'] if item), default=None),
            'account_code': TAX_LATE_FEE_EXPENSE, 'rule_ids': [],
            'sources': group['sources'], 'note': group['note'],
        })
    return components


# ═══════════════════════════════════════════════════════════
# 现金流量表装配策略
# ═══════════════════════════════════════════════════════════

# 现金流量表流水的分组键：只用于组成项分组与排序，不是来源引用类型
# （来源类型一律取 EntityType / ReportSourceKind 成员，见 backend/source_ref.py）。
CF_BANK_GROUP = 'bank_txn'
CF_CASH_GROUP = 'cash_txn'

CF_OUTFLOW_CODES = {
    'CF03', 'CF04', 'CF05', 'CF06', 'CF11', 'CF12', 'CF16', 'CF17', 'CF18',
}
CF_NET_CODES = {
    'net_operating': ('CF01', 'CF02', 'CF03', 'CF04', 'CF05', 'CF06'),
    'net_investing': ('CF08', 'CF09', 'CF10', 'CF11', 'CF12'),
    'net_financing': ('CF14', 'CF15', 'CF16', 'CF17', 'CF18'),
    'net_cash_flow': ('CF01', 'CF02', 'CF03', 'CF04', 'CF05', 'CF06',
                      'CF08', 'CF09', 'CF10', 'CF11', 'CF12',
                      'CF14', 'CF15', 'CF16', 'CF17', 'CF18'),
}


def cf_period(report: dict, column: str):
    """现金流水的追溯区间（字符串口径，与生成器一致）。"""
    periods = report.get('periods') or {}
    if column == 'prior_amount':
        return periods.get('prior_year_start'), periods.get('prior_year_end')
    if column == 'cumulative_amount':
        return periods.get('year_start'), report['period_end']
    return report['period_start'], report['period_end']


def cf_codes_for_row(keys) -> tuple[list[str], bool]:
    """一行的现金流水项目代码；期初/期末行需要带出期初余额。"""
    codes = []
    include_opening = False
    for key in keys:
        if key == 'beginning_cash':
            include_opening = True
        elif key == 'ending_cash':
            include_opening = True
            for code in CF_NET_CODES['net_cash_flow']:
                if code not in codes:
                    codes.append(code)
        elif key in CF_NET_CODES:
            for code in CF_NET_CODES[key]:
                if code not in codes:
                    codes.append(code)
        elif str(key).startswith('CF') and key not in codes:
            codes.append(key)
    return codes, include_opening


def cf_flow_components(entries, codes: list[str]) -> list[dict]:
    """现金流量表按业务流水来源展示，不强行套凭证科目。"""
    wanted = set(codes)
    groups = {}
    for entry in entries:
        if entry.code not in wanted or entry.kind not in (CF_BANK_GROUP, CF_CASH_GROUP):
            continue
        factor = Decimal('-1') if entry.code in CF_OUTFLOW_CODES else Decimal('1')
        ref = SourceRef.from_mapping(entry.ref_payload)
        if ref is None:
            continue
        signed = entry.amount if entry.txn_type == 'inflow' else -entry.amount
        amount = signed * factor
        default_note = '银行流水' if entry.kind == CF_BANK_GROUP else '现金流水'
        group = groups.setdefault(entry.kind, {
            'label': default_note, 'account_code': '', 'amount': Decimal('0'),
            'sources': [], 'dates': [],
        })
        group['amount'] += amount
        group['dates'].append(entry.date)
        group['sources'].append(ref.to_dict(
            verification='system_query', amount=format_amount(amount),
            period=entry.date, note=entry.description or default_note,
        ))
    components = []
    for key in (CF_BANK_GROUP, CF_CASH_GROUP):
        group = groups.get(key)
        if not group or group['amount'] == 0:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max(group['dates']) if group['dates'] else None,
            'account_code': '', 'rule_ids': [], 'sources': group['sources'],
            'note': '现金流量表流水来源，不套用凭证科目',
        })
    return components


def assemble_cash_flow(source: TraceDataSource, report: dict, row: dict,
                       column: str) -> list[dict]:
    """现金流量表：期初余额单列落缺口，流水按业务来源分组。"""
    codes, include_opening = cf_codes_for_row(
        row_data_keys('cash_flow_statement', row.get('line_no')))
    start, end = cf_period(report, column)
    if not start or not end:
        return []
    facts = source.cf_statement(codes, start, end)
    components = []
    if include_opening and facts.opening_balance != 0:
        components.append({
            'label': '期初现金余额', 'amount': format_amount(facts.opening_balance),
            'period': start, 'account_code': '', 'rule_ids': [],
            'sources': [],
            'source_gap': source_gap('期初余额不是本期流水，没有可回查的流水标识'),
            'note': '期初余额不是本期流水',
        })
    if codes:
        components.extend(cf_flow_components(facts.flow_entries, codes))
    return components


# ═══════════════════════════════════════════════════════════
# 三张报表共用的装配口
# ═══════════════════════════════════════════════════════════

# 特殊装配策略按行的取数键登记：行次本身只写在 knowledge.report_rows 的
# 行次表里，分派经 row_data_keys 反查，行次表调整后分派自动跟随，不再双写。
SPECIAL_ASSEMBLIES = {
    ('balance_sheet', 'other_payable'): assemble_other_payable,
    ('balance_sheet', 'inventory'): assemble_inventory,
    ('balance_sheet', TAX_PAYABLE_FIELD): assemble_tax_payable,
    ('balance_sheet', 'retained_earnings'): assemble_retained,
    ('income_statement', 'revenue'): assemble_revenue_invoices,
    ('income_statement', 'cost_of_goods_sold'): assemble_cost_vouchers,
    ('income_statement', 'selling_expenses'): _expense_category_assembly('selling_expenses'),
    ('income_statement', 'administrative_expenses'): _expense_category_assembly('administrative_expenses'),
    ('income_statement', 'financial_expenses'): _expense_category_assembly('financial_expenses'),
    ('income_statement', 'non_operating_expense'): assemble_non_operating,
    ('income_statement', 'tax_late_fee'): assemble_tax_late_fee,
    ('income_statement', 'income_tax_expense'): assemble_income_tax_expense,
}


def resolve_special_assembly(statement: str, line_no):
    """行次 → 特殊装配策略；没有登记的行走通用装配。"""
    for key in row_data_keys(statement, line_no):
        assembly = SPECIAL_ASSEMBLIES.get((statement, key))
        if assembly is not None:
            return assembly
    return None


def special_assembly_conflicts() -> list[str]:
    """行次表与特殊装配登记的一致性自检；返回问题清单，空 = 一致。"""
    problems = []
    for (statement, key), assembly in sorted(SPECIAL_ASSEMBLIES.items()):
        rows = sorted(line_no for (stmt, line_no), keys in report_rows.ROW_KEYS_INDEX.items()
                      if stmt == statement and key in keys)
        if not rows:
            problems.append(f'{statement}: 装配策略 {assembly.__name__} 登记在取数键 '
                            f'{key!r} 上，行次表没有该键')
        elif len(rows) > 1:
            problems.append(f'{statement}: 行次 {rows} 共用取数键 {key!r}，特殊装配分派不唯一')
    return problems


def assemble_trace_components(source: TraceDataSource, report: dict, statement: str,
                              row: dict, column: str, start, end,
                              row_amount=None) -> list[dict]:
    """三张报表共用的装配口：按行次表分派策略，只吃 source 已取好的数据。"""
    line_no = row.get('line_no')
    special = resolve_special_assembly(statement, line_no)
    if special is not None:
        return special(source, start, end)
    if statement == 'balance_sheet':
        return assemble_balance_sheet(source, statement, line_no, column)
    if statement == 'income_statement':
        return assemble_income_statement(source, statement, line_no, row_amount, start, end)
    if statement == 'cash_flow_statement':
        return assemble_cash_flow(source, report, row, column)
    return []
