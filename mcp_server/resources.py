"""Resources — 只读数据提供器 (URI 寻址)

agent 通过 URI 读取系统数据, 用于讲解、对账、自检。

阶段 1 提供 3 个 resource:
- accounting://policy/vat?ref_date=YYYY-MM-DD  增值税政策快照 (ref_date 必填)
- accounting://report/balance-sheet?date=YYYY-MM-DD  资产负债表 + trace
- accounting://ledger/accounts  会计科目表
"""
from datetime import date
from urllib.parse import urlparse, parse_qs

from database import SessionLocal
from errors import BusinessError, ErrorCode
from policy.vat_facts import (
    load_vat_facts,
    describe_small_scale_vat_policy,
    is_small_scale_at_or_above_threshold,
    resolve_small_scale_vat_policy,
)
from policy.entity_profile import load_profile
from operation_result import EntityType
from utils.period import (parse_quarter, quarter_month_periods, quarter_of_month,
                          quarter_period, quarter_start_date, validate_period)
import models_finance


def _parse_date(value: str, label: str) -> date:
    """解析 YYYY-MM-DD；失败时给面向用户的中文提示，不透传解析器原文。"""
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} 格式不对，应为 YYYY-MM-DD，例如 2026-06-30。") from None


def read_resource(uri: str) -> dict:
    """根据 URI 返回 resource 内容。

    URI 格式: accounting://<path>?<query>
    urlparse 会把 scheme 后第一段当作 netloc (如 accounting://policy/vat 中 netloc=policy, path=/vat),
    所以这里用 netloc + path 拼接得到完整路径。

    :raises ValueError: URI 不支持或参数缺失/格式不对（中文用户提示）
    :raises PolicyExpiredError: 政策已到期
    :raises BusinessError: 未指定 ref_date、或 2022 年及以前的小规模口径未自动支持
    """
    parsed = urlparse(uri)
    full_path = parsed.netloc + parsed.path
    query = parse_qs(parsed.query)

    if full_path == "policy/vat":
        return _read_vat_policy(query)
    elif full_path == "policy/vat/applicable":
        return _read_vat_applicable(query)
    elif full_path == "report/balance-sheet":
        return _read_balance_sheet(query)
    elif full_path == "report/income-statement":
        return _read_income_statement(query)
    elif full_path == "ledger/accounts":
        return _read_ledger_accounts()
    else:
        raise ValueError(
            "不支持这个会计资源地址。可用资源：增值税政策快照、增值税政策适用判断、"
            "资产负债表、利润表、会计科目表；请按资源模板填写参数。"
        )


def _read_vat_policy(query: dict) -> dict:
    """增值税政策快照。

    ref_date 必填：政策按所属期分档（见 policy/vat_facts），缺参时不能用当前日期
    猜历史属期的政策，口径同 accounting_check.py 的 BR-21。
    """
    ref_date_str = query.get("ref_date", [None])[0]
    if not ref_date_str:
        raise BusinessError(code=ErrorCode.VAT_POLICY_REF_DATE_REQUIRED)
    ref_date = _parse_date(ref_date_str, "参考日期 ref_date")

    facts = load_vat_facts(ref_date)
    # legal_rates 的 value 是 PolicyFact 对象, 只取 .value
    legal_rates = {}
    for k, v in facts.legal_rates.items():
        legal_rates[k] = str(v.value) if hasattr(v, "value") else str(v)
    return {
        "ref_date": ref_date.isoformat(),
        "small_scale_policy_period": facts.small_scale_policy_period,
        "small_scale_threshold_inclusive": facts.small_scale_threshold_inclusive,
        "small_scale_legal_basis": facts.small_scale_legal_basis,
        "small_scale_official_urls": list(facts.small_scale_official_urls),
        "small_scale_syndicated_rate": str(facts.small_scale_syndicated_rate),
        "small_scale_reduced_rate": str(facts.small_scale_reduced_rate),
        "small_scale_quarterly_exemption": str(facts.small_scale_quarterly_exemption),
        "small_scale_monthly_exemption": str(facts.small_scale_monthly_exemption),
        "general_default_rate": str(facts.general_default_rate),
        "legal_rates": legal_rates,
        "note": (
            describe_small_scale_vat_policy(ref_date) + "；"
            + describe_small_scale_vat_policy(ref_date, "monthly") + "。"
            "小规模普票/未开票交易与专票按被选择的交易/金额处理："
            "2023—2025年按当期有效政策（2023年第1号、2023年第19号）；"
            "2022年及以前按所属期版本（未自动支持，需人工确认）；"
            "一般纳税人适用 13%/9%/6%/0% 税率。"
        ),
    }


def _read_vat_applicable(query: dict) -> dict:
    """增值税政策适用判断 (结合当前账本实际数据)。

    返回实际核定属期的销售额、是否免征、适用税率、剩余免征额度。
    agent 回答"我这个月能不能免征""该开几个点"时用。
    """
    from .account_context import require_account_id
    from decimal import Decimal
    from models_finance import VATDeclaration
    import models

    period = query.get("period", [None])[0]
    if not period:
        raise ValueError(
            "增值税政策适用判断必须提供所属期参数 period，格式为 2026-Q2（季度）或 2026-06（月份）。"
        )

    account_id = require_account_id()
    db = SessionLocal()
    try:
        acc = db.query(models.Account).filter(models.Account.id == account_id).first()
        if not acc:
            raise ValueError(f"当前账本不存在（编号 {account_id}）。")

        # 先按期间取参考日，再按所属期画像解析身份；
        # 主体类型变更后回溯历史期间时不能沿用当前账本类型。
        is_quarterly = "Q" in period
        if is_quarterly:  # 2026-Q2
            year, q_num = parse_quarter(period)
            ref_date = quarter_start_date(year, q_num)
        else:  # 2026-06
            year, month = validate_period(period)
            q_num = quarter_of_month(month)
            ref_date = date(year, month, 1)

        profile = load_profile(db, account_id, ref_date=ref_date)
        taxpayer_type = profile.vat_type
        surcharge_halved_l3 = bool(profile.surcharge_halved_l3)

        from enums import VatFilingCycle
        from policy.taxpayer_context import vat_filing_cycle_for_type
        cycle = vat_filing_cycle_for_type(acc, taxpayer_type)
        if taxpayer_type == "small_scale" and cycle == VatFilingCycle.MONTHLY:
            # 月报纳税人只能逐月判定免税。取本期实际发票/无票销售，不能把没有
            # 申报快照当作零销售；季度查询必须换成具体月份。
            from services.vat_periods import resolve_vat_period, require_cycle_evidence
            from commands.tax_declaration_commands import compute_vat_declaration_facts
            resolved = resolve_vat_period(db, account_id, period, taxpayer_type=taxpayer_type)
            require_cycle_evidence(db, account_id, resolved["period_start"], resolved["end_at"].date())
            result = compute_vat_declaration_facts(db, account_id, period, resolved)["vat_result"]
            facts = load_vat_facts(ref_date)
            policy = resolve_small_scale_vat_policy(ref_date)
            revenue = result.total_revenue_l1
            threshold = result.threshold_amount
            return {
                "period": period, "filing_cycle": cycle, "taxpayer_type": taxpayer_type,
                "surcharge_halved_l3": surcharge_halved_l3,
                "filing_period_revenue": float(revenue),
                "filing_period_vat_payable": float(result.tax_payable),
                "quarterly_revenue": None, "quarterly_vat_payable": None,
                "exempt_threshold": float(threshold),
                "is_at_or_above_threshold": result.is_at_or_above_threshold,
                "ordinary_exempt": result.ordinary_exempt,
                "is_vat_exempt": result.ordinary_exempt,
                "remaining_exemption": float(max(threshold - revenue, Decimal("0")))
                                      if result.ordinary_exempt else 0,
                "applicable_rate": str(policy.reduced_rate),
                "special_invoice_rates": [str(policy.reduced_rate), str(policy.standard_rate)],
                "policy_period": facts.small_scale_policy_period,
                "threshold_inclusive": facts.small_scale_threshold_inclusive,
                "threshold_rule_text": policy.threshold_rule_text(cycle),
                "legal_basis": facts.small_scale_legal_basis,
                "official_urls": list(facts.small_scale_official_urls),
                "policy_note": result.reduction_item + "；按本月发票/无票交易测算，不是实际已申报凭据。",
                "declaration_periods_in_quarter": [period],
            }

        if is_quarterly:
            q_periods = [period]
        elif taxpayer_type == "small_scale":
            q_periods = [quarter_period(year, q_num)]
        else:
            q_periods = quarter_month_periods(year, q_num)
        facts = load_vat_facts(ref_date)
        policy = resolve_small_scale_vat_policy(ref_date) if taxpayer_type == "small_scale" else None

        # 查该季度所有 VAT 申报的 total_revenue_l1 合计
        q_vats = db.query(VATDeclaration).filter(
            VATDeclaration.account_id == account_id,
            VATDeclaration.period.in_(q_periods),
        ).all()
        quarterly_revenue = sum((Decimal(str(v.total_revenue_l1 or 0)) for v in q_vats), Decimal("0"))
        quarterly_vat = sum((Decimal(str(v.vat_payable_l1 or 0)) for v in q_vats), Decimal("0"))

        exempt_threshold = Decimal(str(facts.small_scale_quarterly_exemption))
        at_or_above = (
            is_small_scale_at_or_above_threshold(quarterly_revenue, ref_date)
            if taxpayer_type == "small_scale" else None
        )
        is_exempt = taxpayer_type == "small_scale" and not at_or_above
        remaining = max(exempt_threshold - quarterly_revenue, Decimal("0")) if is_exempt else Decimal("0")
        applicable_rate = (
            facts.small_scale_reduced_rate if taxpayer_type == "small_scale"
            else facts.general_default_rate
        )

        threshold_rule_text = policy.threshold_rule_text() if policy else ""
        special_invoice_rates = (
            [str(policy.reduced_rate), str(policy.standard_rate)] if policy else None
        )

        return {
            "period": period,
            "taxpayer_type": taxpayer_type,
            "surcharge_halved_l3": surcharge_halved_l3,
            "quarterly_revenue": float(quarterly_revenue),
            "quarterly_vat_payable": float(quarterly_vat),
            "exempt_threshold": float(exempt_threshold),
            "is_at_or_above_threshold": at_or_above,
            "ordinary_exempt": is_exempt,
            "is_vat_exempt": is_exempt,
            "remaining_exemption": float(remaining),
            "applicable_rate": str(applicable_rate),
            "special_invoice_rates": special_invoice_rates,
            "policy_period": facts.small_scale_policy_period if taxpayer_type == "small_scale" else "general",
            "threshold_inclusive": facts.small_scale_threshold_inclusive if taxpayer_type == "small_scale" else None,
            "threshold_rule_text": threshold_rule_text,
            "legal_basis": facts.small_scale_legal_basis if taxpayer_type == "small_scale" else "",
            "official_urls": list(facts.small_scale_official_urls) if taxpayer_type == "small_scale" else [],
            "policy_note": (
                describe_small_scale_vat_policy(ref_date)
                + f"。当前季度申报总额 {quarterly_revenue} 元；"
                + ("未达到起征点，普票/未开票交易免征。" if is_exempt else "已达到起征点，全部销售额计税。")
                + "专票按被选择的交易/金额缴税（1% 或放弃减税按 3%），不是整季一刀切；"
                + "本判断只按申报表季度总额做粗略提示，具体以免税交易/专票明细为准。"
                if taxpayer_type == "small_scale"
                else f"一般纳税人: 销项-进项, 默认税率 {applicable_rate}。"
            ),
            "declaration_periods_in_quarter": q_periods,
        }
    finally:
        db.close()


def _read_balance_sheet(query: dict) -> dict:
    """资产负债表 (默认带 trace 追溯链)，与报表页共用统一读取入口。"""
    from .account_context import require_account_id
    from commands.reconciliation_summary import build_reconciliation_summary
    from services.report_statements import read_balance_sheet

    date_str = query.get("date", [None])[0]
    if not date_str:
        raise ValueError("资产负债表必须提供日期参数 date，格式为 YYYY-MM-DD，例如 2026-06-30。")
    _parse_date(date_str, "资产负债表日期参数 date")

    account_id = require_account_id()

    db = SessionLocal()
    try:
        result = read_balance_sheet(
            db, account_id, date_str, trace=True, source_mode=EntityType.INVOICE.value)
        return {
            "date": date_str,
            "account_id": account_id,
            "balance_sheet": result,
            # 与报表页、月结预览同一份核对结果（四行分项，只读）
            "checks": build_reconciliation_summary(db, account_id, as_of_date=date_str),
        }
    finally:
        db.close()


def _read_income_statement(query: dict) -> dict:
    """利润表 (默认带 trace 追溯链)，与报表页共用统一读取入口。"""
    from .account_context import require_account_id
    from services.report_statements import read_income_statement

    start_str = query.get("start", [None])[0]
    end_str = query.get("end", [None])[0]
    if not start_str or not end_str:
        raise ValueError(
            "利润表必须提供开始日期参数 start 和结束日期参数 end，格式为 YYYY-MM-DD，例如 2026-06-01。"
        )
    _parse_date(start_str, "利润表开始日期参数 start")
    _parse_date(end_str, "利润表结束日期参数 end")

    account_id = require_account_id()

    db = SessionLocal()
    try:
        result = read_income_statement(db, account_id, start_str, end_str, trace=True)
        return {
            "start_date": start_str,
            "end_date": end_str,
            "account_id": account_id,
            "income_statement": result,
        }
    finally:
        db.close()


def _read_ledger_accounts() -> dict:
    """会计科目表 (含 is_leaf 标志, 用于录入校验)。"""
    from .account_context import require_account_id

    account_id = require_account_id()
    db = SessionLocal()
    try:
        # 找到当前账本对应的 ledger (通过 Account.code 关联 Ledger.code)
        import models
        account = db.query(models.Account).filter(
            models.Account.id == account_id
        ).first()
        if not account:
            raise ValueError(f"当前账本不存在（编号 {account_id}）。")

        ledger = db.query(models_finance.Ledger).filter(
            models_finance.Ledger.code == account.code
        ).first()
        if not ledger:
            return {"account_id": account_id, "accounts": []}

        items = db.query(models_finance.LedgerAccount).filter(
            models_finance.LedgerAccount.ledger_id == ledger.id,
            models_finance.LedgerAccount.is_active == True,
        ).order_by(models_finance.LedgerAccount.code.asc()).all()

        return {
            "account_id": account_id,
            "ledger_code": ledger.code,
            "accounts": [
                {
                    "code": la.code,
                    "name": la.name,
                    "account_type": la.account_type,
                    "is_leaf": la.is_leaf,
                    "parent_id": la.parent_id,
                }
                for la in items
            ],
        }
    finally:
        db.close()


# Resource 清单 (供 server.py 注册)
RESOURCE_TEMPLATES = [
    {
        "uriTemplate": "accounting://policy/vat?ref_date={ref_date}",
        "name": "增值税政策快照",
        "description": (
            "返回指定日期有效的增值税政策 (税率、起征点、边界是否含本数、法规文号与官方链接)。"
            "用于讲解增值税适用政策、判断小规模核定月/季起征点。"
            "ref_date 必填 (YYYY-MM-DD 所属期参考日)：政策按所属期分档，不传将被拒绝，"
            "系统不会用当前日期代替历史属期。"
        ),
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "accounting://policy/vat/applicable?period={period}",
        "name": "增值税政策适用判断",
        "description": (
            "返回指定期间的增值税政策适用判断: 按核定属期的销售额、是否达到起征点、"
            "普票是否免征、适用税率、剩余免征额度。agent 回答'我这个月或季度能不能免征'时用。"
            "period 格式: 小规模 YYYY-QQ (如 2026-Q2) / 一般纳税人 YYYY-MM (如 2026-06)。"
        ),
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "accounting://report/balance-sheet?date={date}",
        "name": "资产负债表 (含追溯链)",
        "description": (
            "返回指定日期的资产负债表, 字段附 contributions 追溯链。"
            "用于解释报表项目的来源 (凭证/发票/库存流水)。"
        ),
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "accounting://report/income-statement?start={start}&end={end}",
        "name": "利润表 (含追溯链)",
        "description": (
            "返回指定期间的利润表, 字段附 contributions 追溯链。"
            "用于解释收入/成本/费用的构成来源。"
        ),
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "accounting://ledger/accounts",
        "name": "会计科目表",
        "description": (
            "返回当前账本的会计科目表 (含 is_leaf 标志)。"
            "用于录入时校验科目编码、讲解科目层级。"
        ),
        "mimeType": "application/json",
    },
]
