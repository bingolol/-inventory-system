"""本例判断：只用报表下钻可计算的事实核对规则要点，不推断账簿外的事实。

首期只覆盖 5 条样例行。规则没有可计算条件、缺少事实或事实之间无法闭合时，
返回 manual 并说明缺什么；未接入的规则返回 unknown，由前端显示“需人工判断”。
本模块只读，不写数据库，不改变报表金额、警告或导出。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from domain.ledger_sign import signed_by_side
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from account_codes import ADMINISTRATIVE_EXPENSES, APPENDIX_UNSEEDED_CODES, ASSET_DISPOSAL_GAINS, CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, FINANCIAL_EXPENSES, IIT_PAYABLE, INCOME_TAX_EXPENSE, LEGACY_ACCOUNT_CODES, INCOME_TAX_PAYABLE, INVENTORY_COMPONENT_CODES, INVENTORY_GOODS, LOCAL_EDUCATION_SURCHARGE_PAYABLE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, OTHER_PAYABLES, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, PRODUCTION_COST, RAW_MATERIALS, RETAINED_EARNINGS, SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, TAXES_PAYABLE, TAX_LATE_FEE_EXPENSE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER

logger = logging.getLogger('inventory')

APPLICABLE = 'applicable'
MANUAL = 'manual'
UNKNOWN = 'unknown'

VAT_DETAIL_CODES = (VAT_OUTPUT, VAT_INPUT, VAT_SMALL_SCALE, VAT_UNPAID_TRANSFER, VAT_UNPAID)
# 附加税只覆盖城建税、教育费附加、地方教育附加；222113-222120 是规则未覆盖的
# 其他税费明细，不能并入附加税负债。
SURCHARGE_CODES = (CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE)
CIT_CODE = INCOME_TAX_PAYABLE
IIT_CODE = IIT_PAYABLE
KNOWN_TAX_CODES = set(VAT_DETAIL_CODES) | set(SURCHARGE_CODES) | {CIT_CODE, IIT_CODE}

# 存货四类构成按 (rule_id, version) 区分口径：v1 正文按旧科目表把在产品取 1402
# （旧账套 1402 是在产品），v2 起（2026-11-02 生效）在产品改按 4001 生产成本期末
# 借方余额列示。下钻判断按解析出的规则版本选口径，未登记的 (rule_id, version)
# 组合在 judge_case 里返回 unknown，不跨版本混用判据。
INVENTORY_CALIBERS = {
    ('ACC-BS-009', 1): {
        'codes': (RAW_MATERIALS, LEGACY_ACCOUNT_CODES["在产品"], INVENTORY_GOODS, APPENDIX_UNSEEDED_CODES['周转材料']),
        'detail_lines': (
            (RAW_MATERIALS, 10, '原材料'),
            (LEGACY_ACCOUNT_CODES["在产品"], 11, '在产品'),
            (INVENTORY_GOODS, 12, '库存商品'),
            (APPENDIX_UNSEEDED_CODES['周转材料'], 13, '周转材料'),
        ),
        'unclassified_basis': (
            '组成项含未分类期初/回退来源，缺少 1403/1402/1405/1411 分类事实；'
            '规则要求未分类期初不得按名称猜分拆，需人工判断。'
        ),
    },
    ('ACC-BS-009', 2): {
        # v2 口径就是 account_codes 里的存货构成集合，不在这里重抄一遍
        'codes': INVENTORY_COMPONENT_CODES,
        'detail_lines': (
            (RAW_MATERIALS, 10, '原材料'),
            (PRODUCTION_COST, 11, '在产品'),
            (INVENTORY_GOODS, 12, '库存商品'),
            (APPENDIX_UNSEEDED_CODES['周转材料'], 13, '周转材料'),
        ),
        'unclassified_basis': (
            '组成项含未分类期初/回退来源，缺少 1403/4001/1405/1411 分类事实；'
            '规则要求未分类期初不得按名称猜分拆，需人工判断。'
        ),
    },
}
# 下钻要覆盖全部历史口径的存货科目：只按当前口径追溯，会让旧账套 1402 上的
# 在产品余额凭空从组成项里消失，行金额与组成项合计就对不上。
INVENTORY_ALL_CALIBER_CODES = tuple(dict.fromkeys(
    code for caliber in INVENTORY_CALIBERS.values() for code in caliber['codes']))
# 每个 (rule_id) 已接入判断的版本集合；版本升级时在这里登记新版本的口径。
SUPPORTED_VERSIONS = {
    'ACC-BS-039': (1,),
    'ACC-BS-009': (1, 2),
    'ACC-BS-036': (1,),
    'ACC-BS-051': (1,),
    'ACC-IS-031': (1,),
}
PL_CODES = (MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME, NON_OPERATING_INCOME, ASSET_DISPOSAL_GAINS, MAIN_BUSINESS_COST, ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES,
            INCOME_TAX_EXPENSE, NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE)
SKIP_RULE_IDS = ('RULE-PENDING', 'RULE-CONFLICT')


@dataclass(frozen=True)
class CaseContext:
    """一条报表行下钻时可用于本例判断的事实上下文。"""

    statement: str
    line_no: int
    column: str
    amount: Decimal | None
    components: tuple
    report: dict
    snapshot: object
    start: datetime
    end: datetime
    account_type: str = ''


def _money(value) -> str:
    return format(Decimal(value).quantize(Q2, rounding=ROUND_HALF_UP), 'f')


def _fact(label: str, value) -> dict:
    return {'label': label, 'value': value if isinstance(value, str) else _money(value)}


def _result(rule_id: str, status: str, basis: str, facts=()) -> dict:
    return {'rule_id': rule_id, 'status': status, 'basis': basis, 'facts': list(facts)}


def _manual(rule_id: str, basis: str) -> dict:
    return _result(rule_id, MANUAL, basis)


def _unknown(rule_id: str, basis: str) -> dict:
    return _result(rule_id, UNKNOWN, basis)


def _component_total(components) -> Decimal:
    return sum(
        (_d(item.get('amount')) for item in components if item.get('amount') is not None),
        Decimal('0'),
    ).quantize(Q2, rounding=ROUND_HALF_UP)


def _amount_by_code(components) -> dict[str, Decimal]:
    amounts = {}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        if not code:
            continue
        amounts[code] = amounts.get(code, Decimal('0')) + _d(item.get('amount'))
    return {code: amount.quantize(Q2, rounding=ROUND_HALF_UP) for code, amount in amounts.items()}


def _sum_codes(by_code: dict[str, Decimal], codes) -> Decimal:
    return sum((by_code.get(code, Decimal('0')) for code in codes),
               Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP)


def _unlisted_tax_balance(snapshot) -> Decimal:
    """2221 总科目及其未覆盖明细的贷方余额，报表第 36 行不会列示这部分。"""
    total = snapshot.crd_prefix(TAXES_PAYABLE)
    listed = sum((snapshot.crd(code) for code in KNOWN_TAX_CODES), Decimal('0'))
    return (total - listed).quantize(Q2, rounding=ROUND_HALF_UP)


def _row_amount(report: dict, statement: str, line_no: int, column: str):
    """报表行金额；不适用空档按 0 参与恒等式核对（#248 勾稽口径），其余缺值保持 None 不当 0。"""
    for row in report.get(statement) or []:
        if row.get('line_no') == line_no:
            if row.get(f"{column[:-len('_amount')]}_status") == 'not_applicable':
                return _d(0).quantize(Q2, rounding=ROUND_HALF_UP)
            value = row.get(column)
            return None if value is None else _d(value).quantize(Q2, rounding=ROUND_HALF_UP)
    return None


def _balance_period_label(context: CaseContext) -> str:
    """零金额依据的期间措辞：年初列不能写成本期期末。"""
    return '年初' if context.column == 'start_amount' else '本期期末'


def _pl_net(by_code: dict[str, Decimal]) -> Decimal:
    return sum(
        (amount for code, amount in by_code.items()
         if code in PL_CODES or code.startswith(TAXES_AND_SURCHARGES_EXPENSE)),
        Decimal('0'),
    ).quantize(Q2, rounding=ROUND_HALF_UP)


def _guard(context: CaseContext, rule_id: str, statement: str, line_no: int):
    """统一的前置事实检查：上年列、规则目标、行金额不可用时都不下结论。"""
    if context.column == 'prior_amount':
        return _manual(rule_id, '上年列没有对应的本期账本事实，无法自动核对，需人工判断。')
    if context.statement != statement or int(context.line_no) != line_no:
        return _unknown(rule_id, '规则目标与本行不一致，本例判断未执行，需人工判断。')
    if context.amount is None:
        return _manual(rule_id, '报表行金额未知（账本未初始化或该列无值），缺少核对基准，需人工判断。')
    return None


def _judge_other_payable(context: CaseContext, rule_id: str) -> dict:
    blocked = _guard(context, rule_id, 'balance_sheet', 39)
    if blocked:
        return blocked
    by_code = _amount_by_code(context.components)
    total = _component_total(context.components)
    balance = context.snapshot.crd(OTHER_PAYABLES).quantize(Q2, rounding=ROUND_HALF_UP)
    codes = sorted(by_code)
    if any(code != OTHER_PAYABLES for code in codes):
        return _manual(
            rule_id,
            f'组成项包含非 2241 科目（{"、".join(codes)}），规则要求只列 2241 贷方余额，需人工判断。',
        )
    if not context.components and context.amount != 0:
        return _manual(
            rule_id,
            f'本行有金额 {_money(context.amount)} 元但没有逐笔组成项，缺少 2241 明细来源，需人工判断。',
        )
    if balance != context.amount or total != context.amount:
        return _manual(
            rule_id,
            f'2241 贷方余额 {_money(balance)} 元、组成项合计 {_money(total)} 元'
            f'与行金额 {_money(context.amount)} 元不一致，需人工判断。',
        )
    facts = [
        _fact('报表行金额', context.amount),
        _fact('2241 贷方余额', balance),
        _fact('组成项合计', total),
        _fact('差额', context.amount - total),
    ]
    basis = (f'{_balance_period_label(context)} 2241 无贷方余额，本行按 0.00 列示。'
             if context.amount == 0 else
             '本行金额与 2241 其他应付款贷方余额一致，组成项仅来自 2241；'
             '款项性质（员工垫付、非经营性）不在本例可计算范围内。')
    return _result(rule_id, APPLICABLE, basis, facts)


def _judge_inventory(context: CaseContext, rule_id: str, version: int) -> dict:
    blocked = _guard(context, rule_id, 'balance_sheet', 9)
    if blocked:
        return blocked
    caliber = INVENTORY_CALIBERS[(rule_id, version)]
    inventory_codes = caliber['codes']
    detail_lines = caliber['detail_lines']
    by_code = _amount_by_code(context.components)
    total = _component_total(context.components)
    unclassified = [item for item in context.components
                    if not str(item.get('account_code') or '').strip()]
    if unclassified:
        return _manual(rule_id, caliber['unclassified_basis'])
    detail = {}
    pending = []
    for code, line_no, label in detail_lines:
        value = _row_amount(context.report, 'balance_sheet', line_no, context.column)
        detail[code] = value
        if value is None:
            pending.append(label)
    if pending:
        return _manual(
            rule_id,
            f'存货明细行（{"、".join(pending)}）存在待确认项，无法按四类存货核对，需人工判断。',
        )
    codes = sorted(by_code)
    outside = [code for code in codes if code not in inventory_codes]
    if outside:
        return _manual(
            rule_id,
            f'组成项包含存货四类以外的科目（{"、".join(outside)}），无法按规则分类核对，需人工判断。',
        )
    if not context.components and context.amount != 0:
        return _manual(
            rule_id,
            f'本行有金额 {_money(context.amount)} 元但没有逐笔组成项，缺少存货分类来源，需人工判断。',
        )
    detail_total = sum((detail[code] or Decimal('0') for code, _line, _label
                        in detail_lines), Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP)
    if total != context.amount or detail_total != context.amount:
        return _manual(
            rule_id,
            f'存货组成项 {_money(total)} 元、四类明细 {_money(detail_total)} 元'
            f'与行金额 {_money(context.amount)} 元不一致，需人工判断。',
        )
    facts = [_fact('存货行金额', context.amount)]
    for code, _line_no, label in detail_lines:
        facts.append(_fact(label, detail[code]))
    facts.extend([
        _fact('四类明细合计', detail_total),
        _fact('组成项合计', total),
        _fact('差额', context.amount - total),
    ])
    basis = (f'{_balance_period_label(context)}无存货余额，四类明细均为 0.00。'
             if context.amount == 0 else
             '本行由原材料、在产品、库存商品、周转材料四类明细构成，'
             '合计与行金额一致；未发现未分类期初；计价方法不在本例可计算范围内。')
    return _result(rule_id, APPLICABLE, basis, facts)


def _judge_tax_payable(context: CaseContext, rule_id: str) -> dict:
    blocked = _guard(context, rule_id, 'balance_sheet', 36)
    if blocked:
        return blocked
    by_code = _amount_by_code(context.components)
    total = _component_total(context.components)
    if TAXES_PAYABLE in by_code:
        return _manual(rule_id, '组成项使用了 2221 总科目；规则要求按增值税等明细科目列示，需人工判断。')
    other_tax = sorted(set(by_code) - KNOWN_TAX_CODES)
    if other_tax:
        return _manual(
            rule_id,
            f'含规则未覆盖的其他税费明细（{"、".join(other_tax)}），'
            '不能把它们汇总成附加税负债，需人工判断。',
        )
    if not context.components and context.amount != 0:
        return _manual(
            rule_id,
            f'本行有金额 {_money(context.amount)} 元但没有逐笔组成项，缺少税费明细来源，需人工判断。',
        )
    if total != context.amount:
        return _manual(
            rule_id,
            f'税费明细组成项合计 {_money(total)} 元与行金额 {_money(context.amount)} 元不一致，需人工判断。',
        )
    unlisted = _unlisted_tax_balance(context.snapshot)
    if unlisted != 0:
        return _manual(
            rule_id,
            f'{_balance_period_label(context)} 2221 总科目或未覆盖明细存在税费余额 '
            f'{_money(unlisted)} 元，但本行未列示明细；期初/总科目余额不能判为无应交税费，需人工判断。',
        )
    vat = _sum_codes(by_code, VAT_DETAIL_CODES)
    surcharge = _sum_codes(by_code, SURCHARGE_CODES)
    cit = _sum_codes(by_code, (CIT_CODE,))
    iit = _sum_codes(by_code, (IIT_CODE,))
    facts = [
        _fact('报表行金额', context.amount),
        _fact('增值税明细净额', vat),
        _fact('附加税负债', surcharge),
        _fact('应交所得税', cit),
        _fact('应交个人所得税', iit),
        _fact('组成项合计', total),
        _fact('差额', context.amount - total),
    ]
    basis = (f'{_balance_period_label(context)}无应交税费余额，未列示 2221 总科目。'
             if context.amount == 0 else
             '本行按增值税明细、附加税、应交所得税、应交个人所得税明细列示，'
             '未使用 2221 总科目；合计与行金额一致。')
    return _result(rule_id, APPLICABLE, basis, facts)


def _judge_retained_earnings(context: CaseContext, rule_id: str) -> dict:
    blocked = _guard(context, rule_id, 'balance_sheet', 51)
    if blocked:
        return blocked
    by_code = _amount_by_code(context.components)
    total = _component_total(context.components)
    opening = context.snapshot.opening_balance
    opening_retained = _d(opening.retained_earnings_l1) if opening else Decimal('0')
    current_year_profit = context.snapshot.crd(PROFIT_FOR_YEAR).quantize(Q2, rounding=ROUND_HALF_UP)
    distribution = (context.snapshot.crd(PROFIT_DISTRIBUTION) + context.snapshot.crd(RETAINED_EARNINGS)).quantize(Q2, rounding=ROUND_HALF_UP)
    pl_net = _pl_net(by_code)
    if not context.components and context.amount != 0:
        return _manual(
            rule_id,
            f'本行有金额 {_money(context.amount)} 元但没有逐笔组成项，缺少留存收益明细来源，需人工判断。',
        )
    # 与主表第 51 行同一归属：期初留存收益已过账在利润分配（4104），随利润分配只计一次。
    expected = (current_year_profit + distribution + pl_net).quantize(Q2, rounding=ROUND_HALF_UP)
    if total != context.amount or expected != context.amount:
        return _manual(
            rule_id,
            f'未分配利润核对不一致（本年利润 {_money(current_year_profit)} + 利润分配 '
            f'{_money(distribution)} + 损益类 {_money(pl_net)} = {_money(expected)}，'
            f'行金额 {_money(context.amount)}），未解释差异需人工判断。',
        )
    facts = [
        _fact('期初留存收益（已含在利润分配）', opening_retained),
        _fact('本年利润（4103）', current_year_profit),
        _fact('利润分配（4104/3004，含期初留存收益）', distribution),
        _fact('损益类净额', pl_net),
        _fact('组成项合计', total),
        _fact('报表行金额', context.amount),
        _fact('差额', context.amount - total),
    ]
    if pl_net != 0 and current_year_profit != 0:
        basis = ('部分期间已结转、部分未结转：本行由本年利润（4103）、利润分配'
                 '（4104/3004，含期初留存收益）与未结转损益类净额构成，'
                 '期初留存收益只计一次，合计与行金额一致。')
    elif pl_net != 0:
        if distribution != 0:
            basis = ('未结转状态下，本行由利润分配（4104/3004，含期初留存收益）与'
                     '损益类净额构成，未重复计入 4103，期初留存收益只计一次，'
                     '合计与行金额一致。')
        else:
            basis = ('未结转状态下，本行由损益类净额构成，未计入 4103/4104，'
                     '合计与行金额一致。')
    elif current_year_profit != 0:
        if distribution != 0:
            basis = ('已结转状态下，本行由本年利润（4103）与利润分配（4104/3004，'
                     '含期初留存收益）构成，损益类已结平，期初留存收益只计一次，'
                     '合计与行金额一致。')
        else:
            basis = ('已结转状态下，本行由本年利润（4103）构成，损益类已结平，'
                     '合计与行金额一致。')
    elif distribution != 0:
        basis = ('本行金额与利润分配（4104/3004，含期初留存收益）余额一致，'
                 '无本期利润或损益类余额，期初留存收益只计一次。')
    else:
        basis = '本行无本期利润、利润分配或损益类余额，按 0.00 列示。'
    return _result(rule_id, APPLICABLE, basis, facts)


def _judge_income_tax(context: CaseContext, rule_id: str) -> dict:
    blocked = _guard(context, rule_id, 'income_statement', 31)
    if blocked:
        return blocked
    if context.account_type in ('personal', 'individual_business'):
        return _manual(
            rule_id,
            '账本类型为个人/个体工商户，个人所得税/经营所得不在企业所得税规则内，需人工判断。',
        )
    total = _component_total(context.components)
    debit, credit, _ids = context.snapshot.trace_pnl_dc(INCOME_TAX_EXPENSE, context.start, context.end)
    expense_net = signed_by_side(debit, credit, 'debit').quantize(Q2, rounding=ROUND_HALF_UP)
    _accrual_debit, accrual_credit = context.snapshot.per_dc(
        CIT_CODE, context.start, context.end)
    accrual = accrual_credit.quantize(Q2, rounding=ROUND_HALF_UP)
    gross_profit = _row_amount(context.report, 'income_statement', 30, context.column)
    if not context.components and context.amount != 0:
        return _manual(
            rule_id,
            f'本行有金额 {_money(context.amount)} 元但没有 6801 逐笔组成项，需人工判断。',
        )
    if expense_net != context.amount:
        return _manual(
            rule_id,
            f'6801 本期借方净额 {_money(expense_net)} 元与行金额 '
            f'{_money(context.amount)} 元不一致，需人工判断。',
        )
    if total != context.amount:
        return _manual(
            rule_id,
            f'6801 组成项合计 {_money(total)} 元与行金额 {_money(context.amount)} 元不一致，需人工判断。',
        )
    if accrual != expense_net:
        return _manual(
            rule_id,
            f'222105 本期计提 {_money(accrual)} 元与 6801 所得税费用 '
            f'{_money(expense_net)} 元不一致，需人工判断。',
        )
    if context.amount == 0:
        if gross_profit is None:
            return _manual(rule_id, '利润总额未知，无法判断零所得税费用是否适用，需人工判断。')
        if gross_profit > 0:
            return _manual(
                rule_id,
                '本期所得税费用 0.00 且 222105 无计提，但利润总额为正；'
                '是否属个体工商户等不计提情形需人工判断。',
            )
        basis = '本期利润总额为负或零，6801 无发生额、222105 无计提，本行按 0.00 列示。'
    else:
        if gross_profit is None:
            return _manual(
                rule_id,
                '利润总额未知，利润总额不支持自动确认所得税费用，需人工判断。',
            )
        if gross_profit <= 0:
            return _manual(
                rule_id,
                f'本期利润总额 {_money(gross_profit)} 元，'
                '利润总额不支持自动确认所得税费用，需人工判断。',
            )
        basis = '本行金额与 6801 期间借方净额、222105 本期计提一致，利润总额为正。'
    facts = [
        _fact('报表行金额', context.amount),
        _fact('6801 本期借方净额', expense_net),
        _fact('222105 本期计提', accrual),
        _fact('利润总额', gross_profit),
        _fact('差额', context.amount - expense_net),
    ]
    return _result(rule_id, APPLICABLE, basis, facts)


CHECKS = {
    'ACC-BS-039': _judge_other_payable,
    'ACC-BS-009': _judge_inventory,
    'ACC-BS-036': _judge_tax_payable,
    'ACC-BS-051': _judge_retained_earnings,
    'ACC-IS-031': _judge_income_tax,
}


def judge_case(rule_id: str, context: CaseContext, version=None) -> dict:
    """对一个规则版本生成本例判断；未接入的规则或版本返回 unknown。"""
    rule_id = str(rule_id or '').strip()
    check = CHECKS.get(rule_id)
    if check is None:
        return _unknown(rule_id, '该规则未接入本例判断（首期只覆盖 5 条样例行），需人工判断。')
    if version not in SUPPORTED_VERSIONS.get(rule_id, ()):
        return _unknown(rule_id, f'该规则版本 v{version} 尚未接入本例判断，需人工判断。')
    try:
        # 存货是唯一带版本口径差异的规则（v1 1402 / v2 4001），按版本选判据；
        # 其余规则当前只有一个版本口径，不感知 version。
        if rule_id == 'ACC-BS-009':
            return _judge_inventory(context, rule_id, version)
        return check(context, rule_id)
    except Exception:
        logger.exception('本例判断计算失败 rule_id=%s statement=%s line=%s',
                         rule_id, context.statement, context.line_no)
        return _unknown(rule_id, '本例判断计算失败，需人工判断。')


def attach_case_judgements(rules, context: CaseContext) -> None:
    """把 case_judgement 挂到每条已解析规则上；没有规则时不虚构判断。"""
    for rule in rules or []:
        rule_id = str(rule.get('id') or '').strip()
        if not rule_id or rule_id in SKIP_RULE_IDS:
            continue
        rule['case_judgement'] = judge_case(
            rule_id, context, version=rule.get('version'))
