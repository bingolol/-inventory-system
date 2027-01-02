"""税务声明 Command — 增值税/附加税申报声明的命令

VATDeclaration: 用户提交时锁定 VAT 快照（L1 外部输入）
SurchargeDeclaration: 用户录入实际附加税（L1 外部输入）；开放期实际变化才过账，不隐式月结。
"""
from utils.dataclass_compat import dataclass
from dataclasses import field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Optional


from .base import NO_BUSINESS_DATE, Command, CommandHandler, register, dispatch
from .contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from .confirmation import ConfirmationDecl
from .impact_tax_declaration import TAX_DECLARATION_IMPACT, TAX_VOUCHER_CHILD_IMPACT, prepare_tax_child
from .impact_vat_business_info import VAT_BUSINESS_INFO_IMPACT
from models_finance import (
    IncomeTaxDeclaration, OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL,
    SurchargeDeclaration, VATDeclaration,
)
from finance_integration import post_journal
from errors import BusinessError, ErrorCode
from lineage import reads, writes
from utils import _d, Q2
from utils.price import TAX_RATE_QUANT, ROUND_HALF_UP
from policy.entity_profile import build_profile
from services.taxpayer_history import resolve_identity_for_period_by_account

from operation_result import EntityType
from services.tax_declaration_reads import (
    compute_vat_declaration_facts, income_tax_incoming_facts, prepare_income_tax_declaration,
    prepare_surcharge_declaration, prepare_vat_declaration, require_open_revision_voucher,
    tax_intent_effects,
)
from services.tax_voucher_source import active_vat_transfer
from services.tax_declaration_versions import (request_digest, revision_target,
                                                replace_current, version_fields, find_revision_replay)
from uow import begin_immediate


def _validate_revision_source(cmd, db, model, existing, digest):
    return revision_target(db, model, cmd.account_id, cmd.period, existing,
                           expected_current_id=cmd.expected_current_id, revision_reason=cmd.revision_reason,
                           source_evidence=cmd.source_evidence, digest=digest)


def _revision_audit(entity_type):
    def records(cmd, db, result):
        if result.get('replayed'):
            return []
        payload = result.get('declaration', result)
        action = 'correct' if payload.get('supersedes_id') else 'create'
        detail = f"{entity_type}: 期间={cmd.period}, 原版本={payload.get('supersedes_id')}, 当前={payload['id']}, 更正原因={cmd.revision_reason or '首次登记'}"
        return [AuditRecord(action, entity_type, payload['id'], detail,
                            business_source={'period': cmd.period, 'original_declaration_id': payload.get('supersedes_id'),
                                             'declaration_id': payload['id']})]
    return records


def _revision_replay(model, row):
    facts = {column.name: getattr(row, column.name) for column in model.__table__.columns
             if column.name != 'revision_request_digest'}
    return {**version_fields(row), 'period': row.period, 'replayed': True,
            'state': 'current' if row.is_current else 'historical', 'declaration': facts}


def _as_datetime(value):
    """输入契约为日期；库里时间列按北京时间零点存，回显保持时间戳格式。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    return value


# ── VAT 声明 ──

def _vat_digest(cmd):
    return request_digest({'period': cmd.period, 'taxpayer_type': cmd.taxpayer_type,
                           'declared_vat_l1': cmd.declared_vat_l1, 'declared_at': _as_datetime(cmd.declared_at),
                           'source_evidence': cmd.source_evidence, 'reason': cmd.revision_reason})


@dataclass
class DeclareVAT(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    period: str = ""
    taxpayer_type: str = ""
    # 申报事实（双轨）：实际申报数是缴款基准开关；计算值一律保留为建议值不覆盖
    declared_vat_l1: Optional[Decimal] = None
    declared_at: Optional[datetime] = None
    source_evidence: str = ""
    # 兼容 force 意图字段；已有快照须明确原版本、新回执与更正原因。
    force: bool = False
    expected_current_id: Optional[int] = None
    revision_reason: str = ""


    contract = CommandContract(
        impact=TAX_DECLARATION_IMPACT,
        validation=(ValidationCheck("declaration_version_and_actual_source", lambda cmd, db: _validate_vat_intent(cmd, db)),),
        idempotency=IdempotencyDecl(key="expected_current_id", source="原版本ID + 完整税种属期与更正事实摘要，重复读取对应不可变后继版本；不同事实须重读现版本"),
        audit=_revision_audit("vat_declaration"),
        confirmation=ConfirmationDecl(summary="增值税 {period}（原版本 {expected_current_id}），实际申报 {declared_vat_l1}，日期 {declared_at}，依据 {source_evidence}，更正原因 {revision_reason}"),
    )

    def replay_if_already_applied(self, db):
        if not self.force or self.expected_current_id is None:
            return None
        row = find_revision_replay(db, VATDeclaration, self.account_id, self.period, self.expected_current_id, _vat_digest(self))
        return _revision_replay(VATDeclaration, row) if row is not None else None


def _validate_vat_intent(cmd, db):
    resolved, existing = prepare_vat_declaration(db, cmd.account_id, cmd.period, cmd.taxpayer_type, cmd.force,
                                                 declared_vat_l1=cmd.declared_vat_l1)
    _validate_revision_source(cmd, db, VATDeclaration, existing, _vat_digest(cmd))
    if existing is not None and (existing.taxpayer_type != resolved['taxpayer_type']
            or existing.period_start != resolved['period_start'] or existing.period_end != resolved['period_end']):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '原纳税身份/属期与当前规则不一致，历史待核。'})

    if resolved['taxpayer_type'] != 'small_scale':
        facts = compute_vat_declaration_facts(db, cmd.account_id, cmd.period, resolved)
        _move, prior_amount = active_vat_transfer(db, cmd.account_id, cmd.period)
        target = max(Decimal(0), facts['vat_result'].tax_payable)
        if prior_amount != target:
            require_open_revision_voucher(db, cmd.account_id, resolved['period_end'])
    tax_intent_effects(db, VATDeclaration, cmd)


@register(DeclareVAT)
class DeclareVATHandler(CommandHandler):
    # 申报快照七列在此固化：销项（含专票销项）/进项来自发票汇总，建议应纳与留抵来自政策计算，
    # declared_vat_l1 是实际申报数（缺证留空，缴款基准回落建议值）。
    @writes(VATDeclaration.total_revenue_l1)
    @writes(VATDeclaration.output_tax_l1)
    @writes(VATDeclaration.output_tax_special_l1)
    @writes(VATDeclaration.input_tax_l1)
    @writes(VATDeclaration.vat_payable_l1)
    @writes(VATDeclaration.declared_vat_l1)
    @writes(VATDeclaration.carry_forward_l1)
    def handle(self, cmd: DeclareVAT, db: Any) -> Any:
        begin_immediate(db)
        already = cmd.replay_if_already_applied(db)
        if already is not None:
            return already
        _validate_vat_intent(cmd, db)
        resolved, existing = prepare_vat_declaration(
            db, cmd.account_id, cmd.period, cmd.taxpayer_type, cmd.force,
            declared_vat_l1=cmd.declared_vat_l1)
        digest = _vat_digest(cmd)
        replay = revision_target(db, VATDeclaration, cmd.account_id, cmd.period, existing,
                                 expected_current_id=cmd.expected_current_id, revision_reason=cmd.revision_reason,
                                 source_evidence=cmd.source_evidence, digest=digest)
        if replay is not None:
            return _revision_replay(VATDeclaration, replay)
        # 新历史版本的建议字段按同一申报事实计算；旧行内容永远保留。
        facts = compute_vat_declaration_facts(db, cmd.account_id, cmd.period, resolved)
        taxpayer_type = facts["taxpayer_type"]
        period_end = resolved["period_end"]
        form_version = facts["form_version"]
        agg = facts["agg"]
        vat_result = facts["vat_result"]
        carry_forward_l1 = facts["carry_forward_l1"]
        form_2027 = facts["form_2027"]

        if existing and (existing.taxpayer_type != taxpayer_type or existing.period_start != resolved["period_start"]
                         or existing.period_end != period_end):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "历史申报身份或实际周期与当前规则冲突，不能用新口径覆盖原件。"})

        declaration = VATDeclaration(
            account_id=cmd.account_id,
            period=cmd.period,
            taxpayer_type=taxpayer_type,
            total_revenue_l1=vat_result.total_revenue_l1.quantize(Q2, rounding=ROUND_HALF_UP),
            output_tax_l1=agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
            # 小规模销项核对基数只含专票票面税额（普票可结转免税）；一般纳税人不分流，留 NULL
            output_tax_special_l1=((agg["special_tax_1pct"] + agg["special_tax_3pct"])
                                   .quantize(Q2, rounding=ROUND_HALF_UP)
                                   if taxpayer_type != "general" else None),
            output_tax_semantics=OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL,
            input_tax_l1=agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
            vat_payable_l1=vat_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
            declared_vat_l1=_d(cmd.declared_vat_l1).quantize(Q2, rounding=ROUND_HALF_UP) if cmd.declared_vat_l1 is not None else None,
            carry_forward_l1=carry_forward_l1.quantize(Q2, rounding=ROUND_HALF_UP),
            period_start=resolved["period_start"],
            period_end=resolved["period_end"],
            declared_at=_as_datetime(cmd.declared_at),
            source_evidence=cmd.source_evidence,
            form_version=form_version,
            verification_status="verified" if cmd.declared_vat_l1 is not None else "pending",
            snapshot_at=datetime.now(),
        )
        _, prior_move, needs_post, needs_reverse, _, _, _ = tax_intent_effects(db, VATDeclaration, cmd)
        replace_current(db, existing, declaration, cmd.revision_reason, digest)
        if needs_reverse:
            dispatch(ReverseTaxDeclarationVoucher(account_id=cmd.account_id, operator=cmd.operator,
                source_type=EntityType.VAT_TRANSFER_OUT.value, declaration_id=declaration.id, original_move_id=prior_move.id), db)
        if needs_post:
            dispatch(PostTaxDeclarationVoucher(account_id=cmd.account_id, operator=cmd.operator,
                source_type=EntityType.VAT_TRANSFER_OUT.value, declaration_id=declaration.id), db)

        # 未认证进项发票提示（随快照口径一起算好）：可抵扣但尚未认证的专票
        uncertified = facts["uncertified"]

        return {
            **version_fields(declaration),
            "period": cmd.period,
            "taxpayer_type": taxpayer_type,
            "period_start": resolved["period_start"].isoformat(),
            "period_end": resolved["period_end"].isoformat(),
            "legacy_period": False,
            "vat_payable_l1": float(vat_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP)),
            "total_revenue_l1": float(vat_result.total_revenue_l1.quantize(Q2, rounding=ROUND_HALF_UP)),
            "output_tax_l1": float(agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP)),
            "input_tax_l1": float(agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP)),
            "carry_forward_l1": float(carry_forward_l1.quantize(Q2, rounding=ROUND_HALF_UP)),
            "policy_period": vat_result.policy_period,
            "threshold_amount": vat_result.threshold_amount,
            "threshold_inclusive": vat_result.threshold_inclusive,
            "is_at_or_above_threshold": vat_result.is_at_or_above_threshold,
            "ordinary_tax": float(vat_result.ordinary_tax.quantize(Q2, rounding=ROUND_HALF_UP)),
            "special_tax_1pct": float(vat_result.special_tax_1pct.quantize(Q2, rounding=ROUND_HALF_UP)),
            "special_tax_3pct": float(vat_result.special_tax_3pct.quantize(Q2, rounding=ROUND_HALF_UP)),
            "reduction_item": vat_result.reduction_item,
            "declared_vat_l1": float(declaration.declared_vat_l1) if declaration.declared_vat_l1 is not None else None,
            "declared_at": declaration.declared_at.isoformat() if declaration.declared_at else None,
            "source_evidence": declaration.source_evidence,
            "form_version": form_version,
            # 2027 版新表结构（含缺口清单）；2026 及以前属期为 None，前端不渲染新表
            "form_2027": form_2027,
            "verification_status": declaration.verification_status,
            "snapshot_at": declaration.snapshot_at.isoformat(),
            "posting_effect": ("record_only" if taxpayer_type == "small_scale" else
                               ("journal_changed" if needs_reverse or needs_post else "unchanged")),
            "uncertified_invoices": uncertified,
        }


# ── 企业所得税预缴声明 ──

# 官方可选金额字段的展示名：缺项标注与核验说明用中文，英文字段名留在 data 供程序判断
_OFFICIAL_FIELD_LABELS = {
    "actual_tax_payable": "实际应纳所得税额",
    "declared_prepaid_cumulative": "本年累计已预缴所得税额",
    "reduction_amount": "减免所得税额",
    "tax_supplement": "应补（退）所得税额",
}


def _q2_fact(value) -> Optional[Decimal]:
    """官方事实列的输出形态：None 保持 None，不折 0。"""
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _fact_display(value) -> str:
    """官方事实列的审计展示：缺项写「未录入」，不把缺失显示成 0。"""
    if value is None:
        return "未录入"
    return str(_d(value).quantize(Q2, rounding=ROUND_HALF_UP))


def validate_income_tax_fact_formula(quarter, actual_tax_payable,
                                     declared_prepaid_cumulative, tax_supplement,
                                     special_business_prepaid):
    """按官方申报字段核验应补（退）公式，dry_run 与正式执行共用。"""
    due_row = "A100000 第38行" if quarter is None else "A200000 第32行"
    formula_missing = [name for name, value in (
        ("actual_tax_payable", actual_tax_payable),
        ("declared_prepaid_cumulative", declared_prepaid_cumulative),
        ("tax_supplement", tax_supplement),
    ) if value is None]
    if formula_missing:
        return False, due_row, formula_missing
    if quarter is None:
        expected_supplement = (
            actual_tax_payable - declared_prepaid_cumulative).quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        expected_supplement = (
            actual_tax_payable - declared_prepaid_cumulative
            - special_business_prepaid).quantize(Q2, rounding=ROUND_HALF_UP)
    if tax_supplement != expected_supplement:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"{due_row}与官方申报字段不一致：官方本年累计实际应纳 {actual_tax_payable} "
                f"- 官方本年累计已预缴 {declared_prepaid_cumulative} - 特定业务预缴 {special_business_prepaid} "
                f"= {expected_supplement}，但官方应补（退）录入 {tax_supplement}"
            )},
            ai_instruction=(
                f"STOP_RETRYING. 官方申报字段自相矛盾，请按 {due_row} 口径核对原表，"
                "不修改官方金额凑平。"),
        )
    return True, due_row, formula_missing


def _income_digest(cmd):
    return request_digest({**income_tax_incoming_facts(cmd), 'period': cmd.period, 'form_version': cmd.form_version,
                           'source_evidence': cmd.source_evidence, 'notes': cmd.notes,
                           'declared_at': _as_datetime(cmd.declared_at), 'reason': cmd.revision_reason})


@dataclass(kw_only=True)
class DeclareIncomeTax(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    period: str = ""
    force: bool = False
    expected_current_id: Optional[int] = None
    revision_reason: str = ""
    declared_prepaid_cumulative: Optional[Decimal] = None
    tax_supplement: Optional[Decimal] = None
    actual_tax_payable: Optional[Decimal] = None
    reduction_amount: Optional[Decimal] = None
    special_business_prepaid: Decimal
    form_version: str = ""
    source_evidence: str = ""
    notes: str = ""
    declared_at: Optional[datetime] = None


    contract = CommandContract(
        impact=TAX_DECLARATION_IMPACT,
        validation=(ValidationCheck("declaration_version_and_actual_source", lambda cmd, db: _validate_income_intent(cmd, db)),),
        idempotency=IdempotencyDecl(key="expected_current_id", source="原版本ID + 完整税种属期与更正事实摘要，重复读取对应不可变后继版本；不同事实须重读现版本"),
        audit=_revision_audit("income_tax_declaration"),
        confirmation=ConfirmationDecl(summary="所得税 {period}（原版本 {expected_current_id}），实际应纳 {actual_tax_payable}，累计已预缴 {declared_prepaid_cumulative}，应补退 {tax_supplement}，减免 {reduction_amount}，特定业务 {special_business_prepaid}，日期 {declared_at}，依据 {source_evidence}，更正原因 {revision_reason}"),
    )

    def replay_if_already_applied(self, db):
        if not self.force or self.expected_current_id is None:
            return None
        row = find_revision_replay(db, IncomeTaxDeclaration, self.account_id, self.period, self.expected_current_id, _income_digest(self))
        return _revision_replay(IncomeTaxDeclaration, row) if row is not None else None


def _validate_income_intent(cmd, db):
    incoming = income_tax_incoming_facts(cmd)
    parsed, existing = prepare_income_tax_declaration(db, cmd.account_id, cmd.period, cmd.force, incoming=incoming)
    _validate_revision_source(cmd, db, IncomeTaxDeclaration, existing, _income_digest(cmd))
    validate_income_tax_fact_formula(parsed[1], incoming['actual_tax_payable_l1'], incoming['declared_prepaid_cumulative_l1'],
                                     incoming['tax_supplement_l1'], incoming['special_business_prepaid_l1'])


@register(DeclareIncomeTax)
class DeclareIncomeTaxHandler(CommandHandler):
    # A200000/A100000 行次快照在此固化：第 1~4 行/实际利润额来自系统测算（对照槽位），
    # 官方金额字段（实际应纳、累计已预缴、减免、应补退）传入即原样保存为外部申报
    # 事实，未录入的官方列保持 NULL 标缺项待核，不由系统测算顶替。
    @writes(IncomeTaxDeclaration.operating_revenue_l1)
    @writes(IncomeTaxDeclaration.operating_cost_l1)
    @writes(IncomeTaxDeclaration.tax_and_surcharge_l1)
    @writes(IncomeTaxDeclaration.operating_expenses_l1)
    @writes(IncomeTaxDeclaration.actual_profit_l1)
    @writes(IncomeTaxDeclaration.tax_rate_l1)
    @writes(IncomeTaxDeclaration.tax_payable_l1)
    @writes(IncomeTaxDeclaration.reduction_amount_l1)
    @writes(IncomeTaxDeclaration.actual_tax_payable_l1)
    @writes(IncomeTaxDeclaration.cumulative_actual_tax_payable_l1)
    @writes(IncomeTaxDeclaration.declared_prepaid_cumulative_l1)
    @writes(IncomeTaxDeclaration.special_business_prepaid_l1)
    @writes(IncomeTaxDeclaration.tax_supplement_l1)
    def handle(self, cmd: DeclareIncomeTax, db: Any) -> Any:
        import models
        from crud.finance.tax_declarations import generate_income_tax_prepayment

        begin_immediate(db)
        already = cmd.replay_if_already_applied(db)
        if already is not None:
            return already
        _validate_income_intent(cmd, db)
        incoming = income_tax_incoming_facts(cmd)
        (year, quarter, period_start, period_end), existing = prepare_income_tax_declaration(
            db, cmd.account_id, cmd.period, cmd.force, incoming=incoming)
        account = db.query(models.Account).filter(models.Account.id == cmd.account_id).first()
        if not account:
            raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

        digest = _income_digest(cmd)
        replay = revision_target(db, IncomeTaxDeclaration, cmd.account_id, cmd.period, existing,
                                 expected_current_id=cmd.expected_current_id, revision_reason=cmd.revision_reason,
                                 source_evidence=cmd.source_evidence, digest=digest)
        if replay is not None:
            return _revision_replay(IncomeTaxDeclaration, replay)

        system = generate_income_tax_prepayment(db, cmd.account_id, year, quarter)
        # 预缴口径按所属期画像，主体类型变更后回溯历史季度不失真。
        import models
        account = db.query(models.Account).filter(models.Account.id == cmd.account_id).first()
        identity = resolve_identity_for_period_by_account(
            db, cmd.account_id, period_start, period_end)
        profile = build_profile(
            account, period_start, vat_type_override=identity["taxpayer_type_l3"],
            surcharge_halved_l3=account.surcharge_halved_l3 if account else None)

        # 官方申报事实逐列原样保存：传了存值，没传保持 None（缺项待核）。
        # 0 是金额值不是空值；负应补退按原表多缴/退税语义保存。
        # 金额统一从 incoming 取：覆盖拒绝时的差异对比与这里入库用的是同一份取值。
        declared_prepaid = incoming["declared_prepaid_cumulative_l1"]
        reduction = incoming["reduction_amount_l1"]
        actual_tax_payable = incoming["actual_tax_payable_l1"]
        tax_supplement = incoming["tax_supplement_l1"]
        special_prepaid = incoming["special_business_prepaid_l1"]

        formula_verified, due_row, formula_missing = validate_income_tax_fact_formula(
            quarter, actual_tax_payable, declared_prepaid, tax_supplement, special_prepaid)

        # 缺项标注：缺哪个官方字段、哪项核验因此不能完成（不抛错、不补值）。
        missing_official_fields = [name for name, value in (
            ("actual_tax_payable", actual_tax_payable),
            ("declared_prepaid_cumulative", declared_prepaid),
            ("reduction_amount", reduction),
            ("tax_supplement", tax_supplement),
        ) if value is None]
        unverified = []
        if formula_missing:
            unverified.append(
                f"{due_row}公式核验未完成：缺官方"
                + "、".join(_OFFICIAL_FIELD_LABELS[name] for name in formula_missing))
        if actual_tax_payable is None or reduction is None:
            absent = [label for label, value in (
                (_OFFICIAL_FIELD_LABELS["actual_tax_payable"], actual_tax_payable),
                (_OFFICIAL_FIELD_LABELS["reduction_amount"], reduction)) if value is None]
            unverified.append("第27行（实际应纳+减免）核验未完成：缺官方" + "、".join(absent))

        declaration = IncomeTaxDeclaration(
            account_id=cmd.account_id,
            period=cmd.period,
            period_start=period_start,
            period_end=period_end,
            income_type=system["income_type"],
            operating_revenue_l1=system["operating_revenue"],
            operating_cost_l1=system["operating_cost"],
            tax_and_surcharge_l1=system["tax_and_surcharge"],
            operating_expenses_l1=system["operating_expenses"],
            actual_profit_l1=system["actual_profit"],
            tax_rate_l1=_d(system["tax_rate"]).quantize(TAX_RATE_QUANT, rounding=ROUND_HALF_UP),
            # 第27行（A100000 第30行）＝实际应纳+减免：两个官方成分都传了才存官方和，
            # 任一缺失保持 None，不拼系统值。
            tax_payable_l1=(None if actual_tax_payable is None or reduction is None
                            else (actual_tax_payable + reduction).quantize(Q2, rounding=ROUND_HALF_UP)),
            reduction_amount_l1=reduction,
            actual_tax_payable_l1=actual_tax_payable,
            # 官方申报表的金额列即本年累计口径：传了官方实际应纳，累计列存同一官方值；
            # 未传保持 None，不再用「订正差额」推算（GT-D12 旧口径见 fact_source）。
            cumulative_actual_tax_payable_l1=actual_tax_payable,
            declared_prepaid_cumulative_l1=declared_prepaid,
            special_business_prepaid_l1=special_prepaid,
            tax_supplement_l1=tax_supplement,
            fact_source="official",
            # 表单编号默认按属期分表（#299）：季度预缴 A200000 / 年度汇算清缴 A100000
            form_version=cmd.form_version or ("A100000" if quarter is None else "A200000"),
            source_evidence=cmd.source_evidence,
            notes=cmd.notes,
            # 申报日期缺证留空：历史快照的真实申报日不可考时不写「今天」
            declared_at=_as_datetime(cmd.declared_at),
            snapshot_at=datetime.now(),
        )
        if existing and (existing.period_start != period_start or existing.period_end != period_end
                         or existing.income_type != declaration.income_type):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "历史所得税原属期或身份不一致，不能静默重定。"})
        replace_current(db, existing, declaration, cmd.revision_reason, digest)



        declaration_data = {
            **version_fields(declaration),
            "period": cmd.period,
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "income_type": declaration.income_type,
            "operating_revenue_l1": _d(declaration.operating_revenue_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "operating_cost_l1": _d(declaration.operating_cost_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_and_surcharge_l1": _d(declaration.tax_and_surcharge_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "operating_expenses_l1": _d(declaration.operating_expenses_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "actual_profit_l1": _d(declaration.actual_profit_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_rate_l1": _d(declaration.tax_rate_l1).quantize(TAX_RATE_QUANT, rounding=ROUND_HALF_UP),
            "tax_payable_l1": _q2_fact(declaration.tax_payable_l1),
            "reduction_amount_l1": _q2_fact(declaration.reduction_amount_l1),
            "actual_tax_payable_l1": _q2_fact(declaration.actual_tax_payable_l1),
            "cumulative_actual_tax_payable_l1": _q2_fact(declaration.cumulative_actual_tax_payable_l1),
            "declared_prepaid_cumulative_l1": _q2_fact(declaration.declared_prepaid_cumulative_l1),
            "special_business_prepaid_l1": _d(declaration.special_business_prepaid_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_supplement_l1": _q2_fact(declaration.tax_supplement_l1),
            "fact_source": declaration.fact_source,
            "form_version": declaration.form_version,
            "source_evidence": declaration.source_evidence,
            "notes": declaration.notes,
            "declared_at": declaration.declared_at.isoformat() if declaration.declared_at else None,
            "snapshot_at": declaration.snapshot_at.isoformat(),
        }
        return {
            # The first write and revision replay expose the same authoritative
            # version ID; callers read back that exact stored declaration.
            "id": declaration.id,
            "declaration": declaration_data,
            "posting_effect": "record_only",
            "official_fact_check": {
                "formula_verified": formula_verified,
                "missing_official_fields": missing_official_fields,
                "unverified_reason": "；".join(unverified),
            },
            "system_estimate": {
                "tax_payable": system["tax_payable"],
                "actual_tax_payable": system["actual_tax_payable"],
                "cumulative_actual_tax_payable": system["cumulative_actual_tax_payable"],
                "prepaid_tax": system["prepaid_tax"],
                "tax_supplement": system["tax_supplement"],
                # GT-D10：小规模缺值时申报侧同样要带未确认标记与补录提示
                "small_micro_unconfirmed": system["small_micro_unconfirmed"],
                "small_micro_missing": system["small_micro_missing"],
                "reduction_item": system["reduction_item"],
            },
            "differences": {
                "system_vs_declared_tax_payable": (
                    None if actual_tax_payable is None
                    else (actual_tax_payable - _d(system["actual_tax_payable"])).quantize(Q2, rounding=ROUND_HALF_UP)),
                "declared_prepaid_vs_system": (
                    None if declared_prepaid is None
                    else (declared_prepaid - _d(system["prepaid_tax"])).quantize(Q2, rounding=ROUND_HALF_UP)),
            },
        }


# ── 附加税声明 ──

def _surcharge_digest(cmd):
    return request_digest({'period': cmd.period, 'vat_declaration_id': cmd.vat_declaration_id,
                           'components': [cmd.urban_construction_tax_l1, cmd.education_surcharge_l1, cmd.local_education_surcharge_l1],
                           'notes': cmd.notes, 'declared_at': _as_datetime(cmd.declared_at),
                           'source_evidence': cmd.source_evidence, 'reason': cmd.revision_reason})


@dataclass(kw_only=True)
class DeclareSurcharge(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    period: str = ""
    urban_construction_tax_l1: Decimal
    education_surcharge_l1: Decimal
    local_education_surcharge_l1: Decimal
    expected_current_id: Optional[int] = None
    revision_reason: str = ""
    vat_declaration_id: Optional[int] = None
    notes: str = ""
    declared_at: Optional[datetime] = None
    source_evidence: str = ""


    contract = CommandContract(
        impact=TAX_DECLARATION_IMPACT,
        validation=(ValidationCheck("declaration_version_and_actual_source", lambda cmd, db: _validate_surcharge_intent(cmd, db)),),
        idempotency=IdempotencyDecl(key="expected_current_id", source="原版本ID + 完整税种属期与更正事实摘要，重复读取对应不可变后继版本；不同事实须重读现版本"),
        audit=_revision_audit("surcharge_declaration"),
        confirmation=ConfirmationDecl(summary="附加税 {period}（原版本 {expected_current_id}，VAT依据版本 {vat_declaration_id}），城建 {urban_construction_tax_l1}，教育 {education_surcharge_l1}，地方 {local_education_surcharge_l1}，日期 {declared_at}，依据 {source_evidence}，更正原因 {revision_reason}"),
    )

    def replay_if_already_applied(self, db):
        if self.expected_current_id is None:
            return None
        row = find_revision_replay(db, SurchargeDeclaration, self.account_id, self.period, self.expected_current_id, _surcharge_digest(self))
        return _revision_replay(SurchargeDeclaration, row) if row is not None else None


def _validate_surcharge_intent(cmd, db):
    vat, existing = prepare_surcharge_declaration(db, cmd.account_id, cmd.period, cmd.vat_declaration_id)
    _validate_revision_source(cmd, db, SurchargeDeclaration, existing, _surcharge_digest(cmd))
    components = (cmd.urban_construction_tax_l1, cmd.education_surcharge_l1, cmd.local_education_surcharge_l1)
    if any(amount < 0 for amount in components):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '当前附加税登记没有负数退税凭证流程，不能保存负申报金额并假称已过账；请核对正式更正/退税依据。'})
    if ((existing is None and any(amount > 0 for amount in components)) or
            (existing is not None and components != (existing.urban_construction_tax_l1, existing.education_surcharge_l1, existing.local_education_surcharge_l1))):
        require_open_revision_voucher(db, cmd.account_id, vat.period_end)
    tax_intent_effects(db, SurchargeDeclaration, cmd)


@register(DeclareSurcharge)
class DeclareSurchargeHandler(CommandHandler):
    # 三项附加与合计在此固化（新建与冲红重建共用本函数）；计税依据优先快照
    # 增值税实际申报数（依法实际缴纳口径），缺证回落建议值——与缴款基准
    # （crud/finance/tax_declarations.py）同一双轨切换规则。
    @reads(VATDeclaration.declared_vat_l1)
    @reads(VATDeclaration.vat_payable_l1)
    @writes(SurchargeDeclaration.vat_payable_l1)
    @writes(SurchargeDeclaration.urban_construction_tax_l1)
    @writes(SurchargeDeclaration.education_surcharge_l1)
    @writes(SurchargeDeclaration.local_education_surcharge_l1)
    @writes(SurchargeDeclaration.total_l1)
    def handle(self, cmd: DeclareSurcharge, db: Any) -> Any:

        begin_immediate(db)
        already = cmd.replay_if_already_applied(db)
        if already is not None:
            return already
        _validate_surcharge_intent(cmd, db)
        vat_decl, existing = prepare_surcharge_declaration(db, cmd.account_id, cmd.period, cmd.vat_declaration_id)
        surcharge_base = (vat_decl.declared_vat_l1 if vat_decl.declared_vat_l1 is not None else vat_decl.vat_payable_l1)
        components = (cmd.urban_construction_tax_l1, cmd.education_surcharge_l1, cmd.local_education_surcharge_l1)
        total = sum(components, Decimal(0))
        digest = _surcharge_digest(cmd)
        replay = revision_target(db, SurchargeDeclaration, cmd.account_id, cmd.period, existing,
                                 expected_current_id=cmd.expected_current_id, revision_reason=cmd.revision_reason,
                                 source_evidence=cmd.source_evidence, digest=digest)
        if replay is not None:
            return _revision_replay(SurchargeDeclaration, replay)
        money_changed = bool(existing and components != (existing.urban_construction_tax_l1,
                            existing.education_surcharge_l1, existing.local_education_surcharge_l1))
        _, prior_move, needs_post, needs_reverse, _, _, _ = tax_intent_effects(db, SurchargeDeclaration, cmd)

        # 新建
        declaration = SurchargeDeclaration(
            account_id=cmd.account_id,
            period=cmd.period,
            vat_declaration_id=vat_decl.id,
            vat_payable_l1=surcharge_base,
            urban_construction_tax_l1=cmd.urban_construction_tax_l1,
            education_surcharge_l1=cmd.education_surcharge_l1,
            local_education_surcharge_l1=cmd.local_education_surcharge_l1,
            total_l1=total,
            declared_at=_as_datetime(cmd.declared_at),
            source_evidence=cmd.source_evidence,
            verification_status="verified" if cmd.declared_at else "pending",
            notes=cmd.notes,
            status="posted" if total > 0 else "not_required",
        )
        replace_current(db, existing, declaration, cmd.revision_reason, digest)
        accounting_changed = needs_post or needs_reverse
        if needs_reverse:
            dispatch(ReverseTaxDeclarationVoucher(account_id=cmd.account_id, operator=cmd.operator,
                source_type=EntityType.TAX_SURCHARGE.value, declaration_id=declaration.id, original_move_id=prior_move.id), db)
        if needs_post:
            dispatch(PostTaxDeclarationVoucher(account_id=cmd.account_id, operator=cmd.operator,
                source_type=EntityType.TAX_SURCHARGE.value, declaration_id=declaration.id), db)
        # Never close/re-close or adjust income tax from this command. An explicit
        # authorized MonthEndClose owns that separate actual accounting effect.
        fix_result = {"period_close_rerun": False, "income_tax_adjusted": 0,
                      "requires_explicit_month_close": accounting_changed}



        return {
            **version_fields(declaration),
            "period": cmd.period,
            "vat_payable_l1": float(declaration.vat_payable_l1),
            "urban_construction_tax_l1": float(cmd.urban_construction_tax_l1),
            "education_surcharge_l1": float(cmd.education_surcharge_l1),
            "local_education_surcharge_l1": float(cmd.local_education_surcharge_l1),
            "total": float(total),
            "declared_at": declaration.declared_at.isoformat() if declaration.declared_at else None,
            "source_evidence": declaration.source_evidence,
            "verification_status": declaration.verification_status,
            "posted": "new" if not existing else ("reverse_and_rebuild" if money_changed else "no_change"),
            "vat_declaration_id": vat_decl.id,
            "cascade": fix_result,
            "posting_effect": "record_only" if not money_changed and total == 0 else ("unchanged" if existing and not money_changed else "journal_posted"),
        }



def _child_validation(cmd, db):
    from commands.impact_runtime import actual_auth_scope
    prepare_tax_child(db, cmd, actual_auth_scope(db, cmd.account_id))


def _child_audit(cmd, db, result):
    return [AuditRecord('reverse' if isinstance(cmd, ReverseTaxDeclarationVoucher) else 'create',
                        'tax_declaration_voucher', result['voucher_id'],
                        f'明确税源 {cmd.source_type} 申报版本#{cmd.declaration_id} 的单张凭证#{result["voucher_id"]}',
                        business_source={'declaration_id':cmd.declaration_id,'source_type':cmd.source_type,
                                         'original_move_id':getattr(cmd,'original_move_id',None)})]


def _child_day(cmd, db):
    from services.tax_voucher_source import TAX_VOUCHER_SOURCES, declaration_day
    pair=TAX_VOUCHER_SOURCES.get(cmd.source_type)
    row=db.get(pair[0],cmd.declaration_id) if pair else None
    if row is None or row.account_id!=cmd.account_id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'税凭证没有明确同账原申报版本。'})
    return declaration_day(db,pair[0],row)


@dataclass(kw_only=True)
class PostTaxDeclarationVoucher(Command):
    """Internal only: one authorized parent declaration's exact positive voucher."""
    business_date_field = _child_day
    source_type: str
    declaration_id: int
    contract=CommandContract(validation=(ValidationCheck('tax_parent_and_actual_source',_child_validation),),
                              audit=_child_audit,impact=TAX_VOUCHER_CHILD_IMPACT)


@dataclass(kw_only=True)
class ReverseTaxDeclarationVoucher(Command):
    """Internal only: one exact original reversal caused by the new declaration."""
    business_date_field = _child_day
    source_type: str
    declaration_id: int
    original_move_id: int
    contract=CommandContract(validation=(ValidationCheck('tax_parent_and_actual_source',_child_validation),),
                              audit=_child_audit,impact=TAX_VOUCHER_CHILD_IMPACT)


@register(PostTaxDeclarationVoucher)
class PostTaxDeclarationVoucherHandler(CommandHandler):
    def handle(self,cmd,db):
        from commands.impact_runtime import actual_auth_scope
        row, day, payload, move_type, original=prepare_tax_child(db,cmd,actual_auth_scope(db,cmd.account_id))
        move=post_journal(db,cmd.account_id,move_type.value,payload,force=True)
        return {'voucher_id':move.id,'declaration_id':row.id}


@register(ReverseTaxDeclarationVoucher)
class ReverseTaxDeclarationVoucherHandler(CommandHandler):
    def handle(self,cmd,db):
        from commands.impact_runtime import actual_auth_scope
        from finance_integration import reverse_journal, require_reversal_move
        row,day,payload,move_type,original=prepare_tax_child(db,cmd,actual_auth_scope(db,cmd.account_id))
        move=require_reversal_move(reverse_journal(db,cmd.account_id,cmd.source_type,payload['source_id'],force=True,
                          tax_declaration_id=row.id,exact_original_move_id=original.id), '税申报凭证',original.id)
        return {'voucher_id':move.id,'declaration_id':row.id}


def _validate_vat_business_info(cmd, db):
    from crud.vat_business_info import prepare_business_info_payload
    prepare_business_info_payload(cmd.period, cmd.body)


def _audit_vat_business_info(cmd, db, row):
    from crud.vat_business_info import prepare_business_info_payload
    fields = sorted(prepare_business_info_payload(cmd.period, cmd.body))
    return (AuditRecord(
        "upsert", "vat_business_info", row.id, f"业务信息表录入: 属期={cmd.period}",
        business_source={"period": cmd.period, "fields": fields},
    ),)


@dataclass
class UpsertVatBusinessInfo(Command):
    business_date_field = NO_BUSINESS_DATE  # 仅申报业务自述标签，不产生会计期间过账事实
    period: str = ""
    body: dict = field(default_factory=dict)
    contract = CommandContract(
        validation=(ValidationCheck("actual_vat_business_info", _validate_vat_business_info),),
        audit=_audit_vat_business_info,
        impact=VAT_BUSINESS_INFO_IMPACT,
    )


@register(UpsertVatBusinessInfo)
class UpsertVatBusinessInfoHandler(CommandHandler):
    def handle(self, cmd: UpsertVatBusinessInfo, db: Any) -> Any:
        from crud.vat_business_info import prepare_business_info_payload, upsert_business_info
        payload = prepare_business_info_payload(cmd.period, cmd.body)
        return upsert_business_info(db, cmd.account_id, cmd.period, payload)
