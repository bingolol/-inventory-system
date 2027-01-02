"""Read-only preparation of actual tax declaration facts and allowable voucher effects.

HTTP/MCP checks, impact planning and formal handlers use these same source facts.
No accounting mutation, approval, transaction or command dispatch lives here.
"""
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Optional

from errors import BusinessError, ErrorCode
from models_finance import IncomeTaxDeclaration, SurchargeDeclaration, VATDeclaration
from services.tax_declaration_versions import active_declaration
from services.tax_voucher_source import (
    _fail as _invalid, active_vat_transfer, surcharge_components, surcharge_original,
    require_original_for_current,
)
from utils import _d, Q2
from utils.period import quarter_bounds
from utils.price import ROUND_HALF_UP


def require_open_revision_voucher(db, account_id, period_end):
    from services.accounting_periods import is_period_closed, period_label
    if is_period_closed(db, account_id, period_end):
        label = period_label(period_end)
        raise BusinessError(code=ErrorCode.PERIOD_CLOSED,
                            data={"period": label, "action": "税务声明直接新增或改写原期凭证", "business_date": label,
                                  "evidence_only_entry": "/api/historical-tax-evidence"},
                            ai_instruction="STOP_RETRYING. 已关期不能直接新过账或重新计算历史凭证；可以按真实税种分项、属期、申报日期及原件位置先记录历史税务证据（record_historical_tax_evidence，不是已申报快照写入或入账）。若实际需要改原期账，必须明确权限、反结或正式更正后再执行。不要换日期、换工具、自动重结。")


def _q2_or_none(value) -> Optional[Decimal]:
    """差异对比用的金额归一：None 保持 None，不折 0（缺值不等于零）。"""
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _build_override_changes(pairs) -> list:
    """逐项对比旧申报与本次提交，只列真正变化的字段。

    一侧缺值时 delta 记 None：从「未录入」变成数字本身是变化，但差额无从计算，
    不能用 0 或新值冒充差额（差额可解释原则）。
    """
    changes = []
    for field, label, old_value, new_value in pairs:
        old_q2 = _q2_or_none(old_value)
        new_q2 = _q2_or_none(new_value)
        if old_q2 == new_q2:
            continue
        changes.append({
            "field": field,
            "label": label,
            "old": None if old_q2 is None else float(old_q2),
            "new": None if new_q2 is None else float(new_q2),
            "delta": (None if old_q2 is None or new_q2 is None
                      else float(new_q2 - old_q2)),
        })
    return changes


def _override_payload(period: str, tax_type_label: str, declaration_id: int,
                      existing: dict, incoming: dict, changes: list,
                      side_effects: list) -> dict:
    """覆盖确认的错误载荷：属期 + 旧快照标识 + 新旧值 + 逐项差异 + 副作用。

    副作用单列，是因为覆盖不只改数字：增值税会先冲红该属期的转出未交增值税
    凭证再重建，用户确认前必须知道这一点。
    """
    return {
        "period": period,
        "tax_type_label": tax_type_label,
        "declaration_id": declaration_id,
        "existing": {field: None if value is None else float(value)
                     for field, value in existing.items()},
        "incoming": {field: None if value is None else float(value)
                     for field, value in incoming.items()},
        "changes": changes,
        "side_effects": side_effects,
    }


_VAT_OVERRIDE_FIELDS = {
    "total_revenue_l1": "销售额合计",
    "output_tax_l1": "销项税额",
    "input_tax_l1": "进项税额",
    "carry_forward_l1": "上期留抵税额",
    "vat_payable_l1": "建议应纳增值税",
    "declared_vat_l1": "实际申报增值税",
}


_VAT_OVERRIDE_SIDE_EFFECTS = (
    "原申报快照与来源证据永久保留；新增明确的活动更正版本，原关联不自动改写",
    "仅真实转出金额变化才在开放期冲红重建；已闭期间不得普通订正改写凭证",
    "既有附加税与缴款原来源保留，活动版本关联需另行核实",
)


def compute_vat_declaration_facts(db: Any, account_id: int, period: str,
                                  resolved: dict) -> dict:
    """按属期发票汇总与政策口径算出本次申报要落库的快照值（只算不写）。

    正式申报、覆盖前报差异、dry_run 预览三处共用：申报快照那几个金额列只有
    这一个来源，口径变动不会只在某一条路径上生效。
    """
    from crud.finance.tax_declarations import aggregate_vat_invoices, calculate_vat_segment
    from policy.vat_form_2027 import resolve_form_version

    taxpayer_type = resolved["taxpayer_type"]
    period_start = resolved["start_at"]
    period_end_exclusive = resolved["end_at"]
    # 选表按税款所属期起始日，不看申报日期：更正历史属期自然落回旧表（公告第六节）
    form_version = resolve_form_version(period_start.date())

    # 锁定快照：读取所属期数据（区间左闭右开，边界与身份段一致）
    agg = aggregate_vat_invoices(db, account_id, period_start, period_end_exclusive)
    # 申报快照复用发票汇总的所属期画像，避免同一请求重复查询。
    account = agg["account"]
    profile = agg["profile"]
    if profile.vat_type != taxpayer_type:
        raise BusinessError(code=ErrorCode.VAT_PERIOD_TYPE_MISMATCH, data={
            "period": period,
            "taxpayer_type": profile.vat_type,
        })
    carry_forward_l1, vat_result = calculate_vat_segment(db, account, period_start, agg)

    # 已关期的月报旧账若减免凭证与月度实际税额不吻合，不把新的测算冒充历史已核实；
    # 保留原账、原凭证和已有申报，要求先核定依据。未结的正常申报仍可先记录后月结。
    from enums import TaxpayerType
    if taxpayer_type == TaxpayerType.SMALL_SCALE and not resolved["is_quarter"]:
        from policy.vat_facts import ordinary_exemption_transfer_amount, resolve_small_scale_vat_policy
        from services.vat_periods import check_monthly_exemption_history
        target = ordinary_exemption_transfer_amount(
            resolve_small_scale_vat_policy(period_start.date()),
            agg["ordinary_revenue"], agg["ordinary_tax_l1"],
            ordinary_exempt=vat_result.ordinary_exempt)
        check_monthly_exemption_history(db, account_id, period, period_start.date(),
                                        period_end_exclusive.date(), target)

    # 2027 版新表：属期 ≥ 2027-01-01 时额外产出新表结构（含缺口清单）。
    # 旧表路径完全不变——新表结构是**附加**返回，不改动既有六列的语义。
    form_2027 = None
    if form_version == "2027":
        from policy.vat_declaration_2027 import DeclarationFacts, build_main_form
        form_2027 = build_main_form(
            vat_result,
            DeclarationFacts(
                total_revenue=vat_result.total_revenue_l1,
                output_tax=agg["output_tax_l1"],
                input_tax=agg["input_tax_l1"],
                prior_carry_forward=carry_forward_l1,
            ),
            period_start=period_start.date(),
        )

    # 未认证进项发票提示：列出可抵扣但未认证的专票，认证后可在下期抵扣
    uncertified = []
    for inv in agg["in_invoices"]:
        if inv.invoice_type == "special" and inv.certification_status_l3 != "certified":
            uncertified.append({
                "invoice_no": inv.invoice_no,
                "issue_date": inv.issue_date_l1.strftime("%Y-%m-%d") if inv.issue_date_l1 else None,
                "amount_without_tax": float(_d(inv.amount_without_tax_l1)),
                "tax_amount": float(_d(inv.tax_amount_l1)),
                "certification_status": inv.certification_status_l3,
                "hint": "该专票尚未认证，认证后可在下期抵扣进项税额",
            })

    return {
        "taxpayer_type": taxpayer_type,
        "form_version": form_version,
        "agg": agg,
        "vat_result": vat_result,
        "carry_forward_l1": carry_forward_l1,
        "form_2027": form_2027,
        "uncertified": uncertified,
    }


def build_vat_override_preview(db: Any, account_id: int, period: str,
                               resolved: dict, existing,
                               declared_vat_l1=None) -> dict:
    """覆盖前预览：旧快照与本次若提交会写入的值逐项对比。

    拒绝重提与 dry_run 预览共用。只报「已申报」而不报差多少时，
    用户要么盲确认、要么得自己去翻旧申报表。
    """
    facts = compute_vat_declaration_facts(db, account_id, period, resolved)
    vat_result = facts["vat_result"]
    agg = facts["agg"]
    incoming = {
        "total_revenue_l1": vat_result.total_revenue_l1.quantize(Q2, rounding=ROUND_HALF_UP),
        "output_tax_l1": agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "input_tax_l1": agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "carry_forward_l1": facts["carry_forward_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "vat_payable_l1": vat_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "declared_vat_l1": (_d(declared_vat_l1).quantize(Q2, rounding=ROUND_HALF_UP)
                            if declared_vat_l1 is not None else None),
    }
    old = {field: getattr(existing, field) for field in _VAT_OVERRIDE_FIELDS}
    return _override_payload(
        period, "增值税", existing.id, old, incoming,
        _build_override_changes(
            (field, label, old[field], incoming[field])
            for field, label in _VAT_OVERRIDE_FIELDS.items()),
        list(_VAT_OVERRIDE_SIDE_EFFECTS),
    )


def prepare_vat_declaration(db: Any, account_id: int, period: str,
                            taxpayer_type: str, force: bool,
                            allow_existing: bool = False,
                            declared_vat_l1=None):
    """VAT 申报的属期解析与重复快照预检，dry_run 与正式执行共用。

    重复且未要求覆盖时，拒绝载荷里带上旧快照与本次会写入的值的逐项差异。
    """
    from services.vat_periods import resolve_vat_period, require_cycle_evidence

    resolved = resolve_vat_period(
        db, account_id, period, taxpayer_type=taxpayer_type or None)
    require_cycle_evidence(db, account_id, resolved["period_start"], resolved["end_at"].date())
    existing = active_declaration(db, VATDeclaration, account_id, period)
    if existing and not force and not allow_existing:
        raise BusinessError(
            code=ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED,
            data=build_vat_override_preview(
                db, account_id, period, resolved, existing, declared_vat_l1),
        )
    return resolved, existing


_ANNUAL_PERIOD_PATTERN = re.compile(r"^\d{4}$")


def _fact_or_none(value) -> Optional[Decimal]:
    """官方申报事实列的入库形态：传了按分量化保存，没传保持 None（缺项待核）。

    0 是金额值不是空值；缺值不写「看起来中性」的默认值（G-40）。
    """
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _parse_quarter_period(period: str):
    """解析企业所得税申报属期：YYYY-Qn（季度预缴）或 YYYY（年度汇算清缴）。

    年度属期返回 (year, None, 1月1日, 12月31日)；quarter=None 由
    generate_income_tax_prepayment 展开为全年测算。
    """
    if isinstance(period, str) and _ANNUAL_PERIOD_PATTERN.match(period):
        year = int(period)
        return year, None, date(year, 1, 1), date(year, 12, 31)
    if not isinstance(period, str) or "-Q" not in period:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税申报属期必须为 YYYY-Qn 或 YYYY 格式，如 2026-Q3 / 2026"},
        )
    year_s, quarter_s = period.split("-Q", 1)
    try:
        year, quarter = int(year_s), int(quarter_s)
    except ValueError:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税申报属期必须为 YYYY-Qn 或 YYYY 格式，如 2026-Q3 / 2026"},
        )
    if len(year_s) != 4 or quarter not in (1, 2, 3, 4):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税申报属期必须为 YYYY-Qn 或 YYYY 格式，季度取 1-4，如 2026-Q3"},
        )
    start, end_exclusive = quarter_bounds(year, quarter)
    return year, quarter, start.date(), (end_exclusive - timedelta(days=1)).date()


_INCOME_OVERRIDE_FIELDS = {
    "actual_tax_payable_l1": "实际应纳所得税额（第27行）",
    "reduction_amount_l1": "减免所得税额（第28行）",
    "declared_prepaid_cumulative_l1": "本年累计已预缴所得税额（第30行）",
    "special_business_prepaid_l1": "特定业务预缴所得税额（第31行）",
    "tax_supplement_l1": "本期应补（退）所得税额（第32行）",
}


_INCOME_OVERRIDE_SIDE_EFFECTS = (
    "原申报快照与来源证据永久保留；新增明确的活动更正版本，原关联不自动改写",
    "按系统测算重新生成快照的对照列（收入、成本、实际利润、税率）",
    "不影响已生成的凭证：所得税计提凭证由月结产生，申报快照不改动账面",
)


def income_tax_incoming_facts(source) -> dict:
    """本次提交会写入的官方事实列：覆盖差异对比与正式入库共用同一份取值。"""
    return {
        "actual_tax_payable_l1": _fact_or_none(source.actual_tax_payable),
        "reduction_amount_l1": _fact_or_none(source.reduction_amount),
        "declared_prepaid_cumulative_l1": _fact_or_none(
            source.declared_prepaid_cumulative),
        "special_business_prepaid_l1": _d(
            source.special_business_prepaid).quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_supplement_l1": _fact_or_none(source.tax_supplement),
    }


def build_income_tax_override_preview(existing, incoming: dict) -> dict:
    """覆盖前预览：旧申报事实与本次提交的值逐项对比（所得税全部是外部事实）。"""
    old = _income_tax_existing_facts(existing)
    return _override_payload(
        existing.period, "企业所得税", existing.id, old, incoming,
        _build_override_changes(
            (field, label, old[field], incoming[field])
            for field, label in _INCOME_OVERRIDE_FIELDS.items()),
        list(_INCOME_OVERRIDE_SIDE_EFFECTS),
    )


def _income_tax_existing_facts(existing) -> dict:
    """旧申报快照里参与覆盖对比的官方事实列。"""
    return {field: getattr(existing, field) for field in _INCOME_OVERRIDE_FIELDS}


def prepare_income_tax_declaration(db: Any, account_id: int, period: str, force: bool,
                                   allow_existing: bool = False,
                                   incoming: Optional[dict] = None):
    """所得税申报的属期解析与重复快照预检，dry_run 与正式执行共用。

    重复且未要求覆盖时，拒绝载荷里带上旧申报与本次提交的值的逐项差异；
    `incoming` 省略时只报旧快照（差异列表为空），不猜本次要写入什么。
    """
    parsed = _parse_quarter_period(period)
    existing = active_declaration(db, IncomeTaxDeclaration, account_id, period)
    if existing and not force and not allow_existing:
        if incoming is None:
            # 拿不到「本次会写入什么」时只报旧快照，并显式标注无法对比；
            # 空 changes 不能被读成「没有差异」，否则会误导成可以放心覆盖。
            data = _override_payload(
                period, "企业所得税", existing.id,
                _income_tax_existing_facts(existing), {},
                [], list(_INCOME_OVERRIDE_SIDE_EFFECTS))
            data["incoming_unavailable"] = (
                "调用方未提供本次将写入的金额，无法逐项对比；只有旧快照")
            raise BusinessError(
                code=ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED, data=data)
        raise BusinessError(
            code=ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED,
            data=build_income_tax_override_preview(existing, incoming),
        )
    return parsed, existing


def prepare_surcharge_declaration(db: Any, account_id: int, period: str, vat_declaration_id=None):
    vat_decl = active_declaration(db, VATDeclaration, account_id, period)
    if not vat_decl:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"期间 {period} 的 VAT 尚未申报，请先提交 VAT 申报"},
        )
    from services.vat_periods import require_cycle_evidence
    require_cycle_evidence(db, account_id, vat_decl.period_start, vat_decl.period_end + timedelta(days=1))
    existing = active_declaration(db, SurchargeDeclaration, account_id, period)
    if vat_declaration_id is not None:
        selected = db.query(VATDeclaration).filter_by(account_id=account_id, period=period, id=vat_declaration_id).one_or_none()
        if selected is None or (not selected.is_current and (existing is None or selected.id != existing.vat_declaration_id)):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "申报依据不属于当前属期或既有原申报版本。"})
        vat_decl = selected
    elif existing is not None and existing.vat_declaration_id != vat_decl.id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "增值税活动版本已变；须显式选择原VAT依据或新版本并核对附加税，不自动改归属。", "original_vat_declaration_id": existing.vat_declaration_id, "current_vat_declaration_id": vat_decl.id})
    return vat_decl, existing


def tax_intent_effects(db, model, intent):
    """Return current fact, actual source, permissible voucher child kinds/date.

    This is shared with the handler. Financial arithmetic remains in the existing
    VAT calculation and voucher engine, not duplicated in scope declarations.
    """
    if model is VATDeclaration:
        resolved, old = prepare_vat_declaration(db, intent.account_id, intent.period, intent.taxpayer_type, intent.force,
                                                       declared_vat_l1=intent.declared_vat_l1)
        facts = compute_vat_declaration_facts(db, intent.account_id, intent.period, resolved)
        day = resolved['period_end']
        original = None
        post = reverse = False
        if resolved['taxpayer_type'] != 'small_scale':
            original, prior_amount = active_vat_transfer(db, intent.account_id, intent.period)
            target = max(Decimal(0), facts['vat_result'].tax_payable)
            if not old and original is not None and prior_amount != target:
                raise _invalid('既有VAT转出与本次首次申报建议差异需核，不新记第二张。')
            if prior_amount != target:
                require_open_revision_voucher(db, intent.account_id, day)
                reverse = original is not None
                post = target > 0
        if reverse:
            if old is None:
                raise _invalid('缺明确原申报不能自动冲正税凭证。')
            require_original_for_current(db, old, original)
        return old, original, post, reverse, day, facts, None
    if model is SurchargeDeclaration:
        vat, old = prepare_surcharge_declaration(db, intent.account_id, intent.period, intent.vat_declaration_id)
        day = vat.period_end
        values = surcharge_components(intent)
        changed = old is None or values != surcharge_components(old)
        original = surcharge_original(db, intent.account_id, intent.period, old) if changed else None
        reverse = bool(changed and original)
        post = changed and sum(values, Decimal(0)) > 0
        if post or reverse:
            require_open_revision_voucher(db, intent.account_id, day)
        if reverse:
            require_original_for_current(db, old, original)
        return old, original, post, reverse, day, None, vat
    parsed, old = prepare_income_tax_declaration(db, intent.account_id, intent.period, intent.force,
                                                        incoming=income_tax_incoming_facts(intent))
    return old, None, False, False, parsed[3], None, None
