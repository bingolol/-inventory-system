from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from crud.finance import aggregate_vat_invoices
from services.report_reads import income_tax_base, require_report_field
from policy.qualification import resolve_filing_qualification
from utils.period import quarter_of_date
from services.report_statements import read_income_statement
from crud.finance.tax_declarations import vat_segments
from policy.policy_engine import (
    calculate_income_tax as policy_income_tax,
)
from policy.surcharge_facts import (edu_surcharge_threshold, effective_rates,
                                    is_edu_surcharge_exempt, load_surcharge_facts)
from policy.vat_facts import resolve_small_scale_vat_policy
from policy.taxpayer_context import vat_filing_cycle_for_type
from enums import VatFilingCycle
from utils import _d, Q2
from utils.price import tax_from_rate, ROUND_HALF_UP


def build_module_vat(db: Session, account_id: int, start_date: datetime, end_date: datetime,
                     account):
    """按身份段汇总季度增值税：逐段用各自身份计税后相加，段明细随响应返回。"""
    from services.vat_periods import require_cycle_evidence
    require_cycle_evidence(db, account_id, start_date.date(), end_date.date())
    agg = aggregate_vat_invoices(db, account_id, start_date, end_date, account=account)
    profile = agg["profile"]

    vat_payable, carry_forward_l1, details = vat_segments(db, account, agg)
    ordinary_tax = Decimal("0")
    special_tax_1pct = Decimal("0")
    special_tax_3pct = Decimal("0")
    policy_period = ""
    reduction_item = ""
    small_result = None
    small_policy = None
    small_results = []
    segments = []
    for segment, segment_result in details:
        segment_profile = segment["profile"]
        # 一般纳税人保持旧语义：ordinary_tax 取销项税额；小规模取普票拆分的税额。
        ordinary_tax += (
            segment_result.ordinary_tax if segment_profile.vat_type == "small_scale"
            else segment_result.tax_payable_gross
        )
        special_tax_1pct += segment_result.special_tax_1pct
        special_tax_3pct += segment_result.special_tax_3pct
        policy_period = segment_result.policy_period or policy_period
        reduction_item = segment_result.reduction_item or reduction_item
        if segment_profile.vat_type == "small_scale":
            small_result = segment_result
            small_results.append(segment_result)
            small_policy = resolve_small_scale_vat_policy(segment["start"].date())
        segments.append({
            "taxpayer_type": segment_profile.vat_type,
            "filing_cycle": vat_filing_cycle_for_type(account, segment_profile.vat_type),
            "ordinary_exempt": segment_result.ordinary_exempt,
            "taxpayer_type_label": "小规模纳税人" if segment_profile.vat_type == "small_scale" else "一般纳税人",
            "period_start": segment["start"].strftime("%Y-%m-%d"),
            "period_end": (segment["end_exclusive"] - timedelta(days=1)).strftime("%Y-%m-%d"),
            "revenue": float(segment["output_total"].quantize(Q2, rounding=ROUND_HALF_UP)),
            "vat_payable": float(segment_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP)),
        })

    total_revenue_l1 = agg["output_total"].quantize(Q2, rounding=ROUND_HALF_UP)
    ordinary_rev = agg["ordinary_revenue"].quantize(Q2, rounding=ROUND_HALF_UP)
    special_rev = agg["special_revenue"].quantize(Q2, rounding=ROUND_HALF_UP)
    filing_cycle = vat_filing_cycle_for_type(account, profile.vat_type)
    monthly_small = profile.vat_type == "small_scale" and filing_cycle == VatFilingCycle.MONTHLY
    if profile.vat_type == "small_scale":
        policy = small_policy or resolve_small_scale_vat_policy(start_date.date())
        exemption_threshold = float(policy.threshold_for_cycle(filing_cycle))
        is_under = (all(not result.is_at_or_above_threshold for result in small_results)
                    if small_results else None)
        threshold_rule_text = policy.threshold_rule_text(filing_cycle)
        special_invoice_rule_text = policy.special_invoice_rule_text()
        special_tax_rate = (
            f"{int(policy.reduced_rate * 100)}% / {int(policy.standard_rate * 100)}%（按交易选择）"
        )
        ordinary_tax_rate_text = (f"各月分别判断，达到起征点的月份按 {int(policy.reduced_rate * 100)}% 计税"
                                  if monthly_small else f"按 {int(policy.reduced_rate * 100)}% 计税")
        if monthly_small:
            reduction_item = "季度为各月独立测算合计；请查看各月明细"
    else:
        exemption_threshold = None
        is_under = None
        threshold_rule_text = ""
        special_invoice_rule_text = ""
        special_tax_rate = None
        ordinary_tax_rate_text = None

    return {
        "taxpayer_type": profile.vat_type,
        "taxpayer_type_label": "小规模纳税人" if profile.vat_type == "small_scale" else "一般纳税人",
        "quarterly_total": float(total_revenue_l1),
        "filing_cycle": filing_cycle,
        "exemption_threshold": exemption_threshold, "is_under_threshold": is_under,
        "threshold_rule_text": threshold_rule_text,
        "special_invoice_rule_text": special_invoice_rule_text,
        "policy_period": policy_period,
        "ordinary_revenue": float(ordinary_rev),
        "ordinary_tax": float(ordinary_tax.quantize(Q2, rounding=ROUND_HALF_UP)),
        "ordinary_tax_rate_text": ordinary_tax_rate_text,
        "ordinary_exempt": (all(result.ordinary_exempt for result in small_results)
                            if small_results else None),
        "special_revenue": float(special_rev),
        "special_tax_1pct": float(special_tax_1pct.quantize(Q2, rounding=ROUND_HALF_UP)),
        "special_tax_3pct": float(special_tax_3pct.quantize(Q2, rounding=ROUND_HALF_UP)),
        "special_tax_rate": special_tax_rate,
        "vat_payable_l1": float(vat_payable.quantize(Q2, rounding=ROUND_HALF_UP)),
        "reduction_item": reduction_item,
        "input_tax_l1": float(agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP)),
        "output_tax_l1": float(agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP)) if profile.vat_type == "general" else None,
        "carry_forward_l1": float(carry_forward_l1.quantize(Q2, rounding=ROUND_HALF_UP)) if profile.vat_type == "general" else None,
        "segments": segments,
    }


def build_module_surcharge(vat_payable_l1: float, surcharge_halved_l3: bool, urban_tier: str,
                           ref_date: Optional[date] = None,
                           *, quarterly_sales: Optional[float] = None,
                           apply_edu_exemption: bool = False,
                           filing_cycle: str = VatFilingCycle.QUARTERLY):
    """附加税 = 城建税 + 教育费附加 + 地方教育附加，附在增值税之上。

    税率从 policy/surcharge_facts.py 事实源读取，禁止硬编码；
    urban_tier 来自账本级配置（Account.urban_tax_rate_tier_l3），缺值即报错。
    ref_date 传所属期末日：政策按所属期取，不按"今天"取——今天复算历史季度时，
    当期有效的减征会算没。缺省才落回今天（供无属期的参考计算使用）。

    教育费附加/地方教育附加免征（财税〔2016〕12 号，季度销售额不超过 30 万含本数）
    只用 policy.is_edu_surcharge_exempt 判定，不在本模块复制阈值；apply_edu_exemption
    由调用方按申报口径决定（小规模按季申报才拿季度销售额判断，一般纳税人按月，
    本模块没有月销售额，不能套季度口径）。
    """
    facts = load_surcharge_facts(ref_date=ref_date, urban_tier=urban_tier)
    rates = effective_rates(facts, halved=surcharge_halved_l3)
    edu_exempt = bool(
        apply_edu_exemption and quarterly_sales is not None
        and is_edu_surcharge_exempt(Decimal(str(quarterly_sales)), filing_cycle)
    )

    period_unit = "月度" if filing_cycle == VatFilingCycle.MONTHLY else "季度"
    exemption_text = f"{period_unit}销售额不超过 {edu_surcharge_threshold(filing_cycle):,.0f} 元"
    base = Decimal(str(vat_payable_l1 or 0))
    total = tax_from_rate(base, rates.urban_construction_tax if edu_exempt else rates.total)

    def _item(name: str, nominal_rate: Decimal, effective_rate: Decimal, law: str,
              exempt: bool = False) -> dict:
        amount = Decimal("0.00") if exempt else tax_from_rate(base, effective_rate)
        item = {"name": name, "rate": f"{float(nominal_rate) * 100:.0f}%",
                "amount": float(amount), "law": law}
        if exempt:
            item["exempt"] = True
            item["exempt_reason"] = exemption_text + "，免征（财税〔2016〕12 号）"
        return item

    breakdown = [
        _item("城市建设维护税", facts.urban_construction_tax_rate,
              rates.urban_construction_tax, "《城市维护建设税法》"),
        _item("教育费附加", facts.education_surcharge_rate,
              rates.education_surcharge, "《征收教育费附加暂行规定》", exempt=edu_exempt),
        _item("地方教育附加", facts.local_education_surcharge_rate,
              rates.local_education_surcharge, "财税〔2011〕13号", exempt=edu_exempt),
    ]

    reduction_notes = []
    if surcharge_halved_l3:
        reduction_notes.append("您是小型微利企业/个体工商户/小规模纳税人，享受六税两费减半征收。")
    else:
        reduction_notes.append("按法定税率全额征收。")
    if edu_exempt:
        reduction_notes.append(exemption_text + "，教育费附加与地方教育附加免征。")

    return {
        "vat_payable_l1": float(base),
        "breakdown": breakdown,
        "total": float(total),
        "full_rate": f"{float(facts.total_rate) * 100:.0f}%",
        "effective_rate": f"{float(rates.urban_construction_tax if edu_exempt else rates.total) * 100:.1f}%",
        "is_halved": surcharge_halved_l3,
        "edu_surcharge_exempt": edu_exempt,
        "reduction_note": "".join(reduction_notes),
    }


def build_module_income_tax(db: Session, account_id: int, start_date: datetime, end_date: datetime, profile):
    is_data = read_income_statement(
        db, account_id,
        start_date.strftime("%Y-%m-%d"),
        (end_date - timedelta(days=1)).strftime("%Y-%m-%d"),
    )

    def amount(key, label):
        return _d(require_report_field(is_data, key, label)).quantize(Q2, rounding=ROUND_HALF_UP)

    revenue, cost, tax_surcharge, total_opex, profit = income_tax_base(is_data)
    admin_exp = amount("administrative_expenses", "利润表管理费用")
    selling_exp = amount("selling_expenses", "利润表销售费用")
    fin_exp = amount("financial_expenses", "利润表财务费用")
    non_op_income = amount("non_operating_income", "利润表营业外收入")
    non_op_expense = amount("non_operating_expense", "利润表营业外支出")
    taxable_income = max(profit, Decimal("0"))

    tax_result = policy_income_tax(
        profile=profile, profit=taxable_income, ref_date=start_date.date(),
        qualification=resolve_filing_qualification(
            db, account_id, start_date.year, quarter_of_date(start_date.date())),
    )

    steps = []
    steps.append({"label": "营业收入", "value": float(revenue),
                  "explain": "这个季度卖货收到的全部钱（不含增值税）。对应科目 6001 主营业务收入 + 6051 其他业务收入", "cls": "positive"})
    if cost > 0:
        steps.append({"label": "减：营业成本", "value": float(-cost),
                      "explain": "卖掉这批货，当初你进货花了多少钱。对应科目 6401 主营业务成本", "cls": "negative"})
    if admin_exp > 0:
        steps.append({"label": "减：管理费用", "value": float(-admin_exp),
                      "explain": "房租、水电、办公用品、工资等日常运营开销，科目代码 6601", "cls": "negative"})
    if selling_exp > 0:
        steps.append({"label": "减：销售费用", "value": float(-selling_exp),
                      "explain": "广告宣传、运输包装等销售相关支出，科目代码 6602", "cls": "negative"})
    if fin_exp > 0:
        steps.append({"label": "减：财务费用", "value": float(-fin_exp),
                      "explain": "银行手续费、贷款利息等，科目代码 6603", "cls": "negative"})
    if tax_surcharge > 0:
        steps.append({"label": "减：税金及附加", "value": float(-tax_surcharge),
                      "explain": "附加税（城建税、教育费附加等），科目代码 6403", "cls": "negative"})
    if non_op_income > 0:
        steps.append({"label": "加：营业外收入", "value": float(non_op_income),
                      "explain": "非日常经营带来的收入，如小规模增值税免税转入。科目 6301 + 6111", "cls": "positive"})
    if non_op_expense > 0:
        steps.append({"label": "减：营业外支出", "value": float(-non_op_expense),
                      "explain": "非日常经营的支出：6701 其他营业外支出 + 6711 税收滞纳金明细", "cls": "negative"})

    steps.append({"label": "应纳税所得额", "value": float(taxable_income),
                  "explain": f"利润 = 收入 {float(revenue)} - 成本 {float(cost)} - 费用 {float(total_opex)} - 税金 {float(tax_surcharge)} + 营业外 {float(non_op_income - non_op_expense)} = {float(profit)}"
                             + ("。本期亏损，应纳税所得额按 0 列示。" if profit < 0 else ""),
                  "cls": "subtotal"})

    entity_label = ""
    applied_type = tax_result.applied_income_type
    if tax_result.small_micro_unconfirmed:
        entity_label = tax_result.reduction_item
    elif applied_type == "personal":
        entity_label = "个体工商户，不缴纳企业所得税（缴个人所得税，本系统不处理）"
    elif applied_type == "small_micro":
        entity_label = "小型微利企业（年利润 ≤ 300 万、从业人数 ≤ 300 人、资产总额 ≤ 5000 万），实际税率 5%（= 法定税率 25% × 优惠减按 20%）"
    else:
        entity_label = "一般企业，法定税率 25%"

    steps.append({"label": "适用税率", "value": f"{float(tax_result.tax_rate) * 100:.1f}%",
                  "explain": entity_label, "cls": "rate"})
    if float(tax_result.reduction_amount) > 0:
        steps.append({"label": "减免税额", "value": float(-tax_result.reduction_amount),
                      "explain": tax_result.reduction_item, "cls": "reduction"})
    steps.append({"label": "企业所得税参考值" if tax_result.small_micro_unconfirmed else "应纳企业所得税",
                  "value": float(tax_result.tax_payable),
                  "explain": f"应纳税所得额 {taxable_income} 元，减免 {tax_result.reduction_amount} 元后，税额为 {tax_result.tax_payable} 元",
                  "cls": "result"})

    return {
        "revenue": float(revenue), "cost": float(cost), "total_opex": float(total_opex),
        "tax_surcharge": float(tax_surcharge), "non_op_income": float(non_op_income),
        "non_op_expense": float(non_op_expense), "taxable_income": float(taxable_income),
        "tax_rate": float(tax_result.tax_rate), "tax_payable": float(tax_result.tax_payable),
        "reduction_amount": float(tax_result.reduction_amount), "reduction_item": tax_result.reduction_item,
        "entity_type": applied_type,
        "small_micro_unconfirmed": tax_result.small_micro_unconfirmed,
        "small_micro_missing": tax_result.small_micro_missing,
        "is_loss": float(taxable_income) <= 0 and applied_type != "personal",
        "is_personal": applied_type == "personal", "steps": steps,
    }
