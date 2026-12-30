"""税务声明 Command — 增值税/附加税申报声明的命令

VATDeclaration: 用户提交时锁定 VAT 快照（L1 外部输入）
SurchargeDeclaration: 用户录入实际附加税（L1 外部输入）；开放期实际变化才过账，不隐式月结。
"""
import re
from utils.dataclass_compat import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Optional


from .base import NO_BUSINESS_DATE, Command, CommandHandler, register, dispatch
from .contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from .confirmation import ConfirmationDecl
from .impact_tax_declaration import TAX_DECLARATION_IMPACT, TAX_VOUCHER_CHILD_IMPACT, tax_intent_effects, prepare_tax_child
from models_finance import (
    IncomeTaxDeclaration, OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL,
    SurchargeDeclaration, VATDeclaration,
)
from finance_integration import post_journal
from errors import BusinessError, ErrorCode
from lineage import reads, writes
from utils import _d, Q2
from utils.price import TAX_RATE_QUANT, ROUND_HALF_UP
from utils.period import quarter_bounds
from policy.entity_profile import build_profile
from services.taxpayer_history import resolve_identity_for_period_by_account

from utils.period import period_hash
from operation_result import EntityType
from services.tax_declaration_versions import (active_declaration, request_digest, revision_target,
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


def _active_vat_transfer(db, account_id, period):
    """Read exact actual posted original and its two accounting sides, not first row/order."""
    from finance_integration import find_reversible_original_move
    from models_finance import AccountMoveLine, LedgerAccount
    from account_codes import VAT_UNPAID, VAT_UNPAID_TRANSFER
    from services.tax_voucher_source import active_tax_move
    original = active_tax_move(db, account_id, EntityType.VAT_TRANSFER_OUT.value, period)
    if original is None:
        return None, Decimal(0)
    source_id = period_hash(period, 'vat_xfer')
    candidate = find_reversible_original_move(db, original.ledger_id, EntityType.VAT_TRANSFER_OUT.value, source_id, force=True)
    if candidate is None or candidate.id != original.id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={'details': 'VAT转出旧凭证冲红来源冲突，不能猜最新编号。'})
    lines = db.query(AccountMoveLine, LedgerAccount.code).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == original.id, LedgerAccount.ledger_id == original.ledger_id).all()
    amount = _d(original.amount_total_l2)
    actual = {(code, _d(line.debit_l2), _d(line.credit_l2)) for line, code in lines}
    if amount <= 0 or len(lines) != 2 or actual != {(VAT_UNPAID_TRANSFER, amount, Decimal(0)), (VAT_UNPAID, Decimal(0), amount)}:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={'details': 'VAT转出原凭证借贷事实不明或冲突，不能按金额猜。'})
    return original, amount


def _require_open_revision_voucher(db, account_id, period_end):
    from services.accounting_periods import is_period_closed, period_label
    if is_period_closed(db, account_id, period_end):
        label = period_label(period_end)
        raise BusinessError(code=ErrorCode.PERIOD_CLOSED,
                            data={"period": label, "action": "税务声明直接新增或改写原期凭证", "business_date": label,
                                  "evidence_only_entry": "/api/historical-tax-evidence"},
                            ai_instruction="STOP_RETRYING. 已关期不能直接新过账或重新计算历史凭证；可以按真实税种分项、属期、申报日期及原件位置先记录历史税务证据（record_historical_tax_evidence，不是已申报快照写入或入账）。若实际需要改原期账，必须明确权限、反结或正式更正后再执行。不要换日期、换工具、自动重结。")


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


# ── 覆盖前报差异（VAT / 所得税共用） ──
#
# 同一属期重复申报不是单纯的「已存在」：更正是独立有依据的新版本，
# 原值作为历史版本保留。更正前逐项交回新旧事实，
# 由调用方报给用户、用户确认后才允许带 force=True 重提。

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


# 覆盖差异的比对列：申报快照里业务看得懂的六个金额，属期与身份本身不算金额差异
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
    from crud.finance import aggregate_vat_invoices
    from crud.finance.tax_declarations import calculate_vat_segment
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


def _validate_vat_intent(cmd, db):
    resolved, existing = prepare_vat_declaration(db, cmd.account_id, cmd.period, cmd.taxpayer_type, cmd.force,
                                                 declared_vat_l1=cmd.declared_vat_l1)
    _validate_revision_source(cmd, db, VATDeclaration, existing, _vat_digest(cmd))
    if existing is not None and (existing.taxpayer_type != resolved['taxpayer_type']
            or existing.period_start != resolved['period_start'] or existing.period_end != resolved['period_end']):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '原纳税身份/属期与当前规则不一致，历史待核。'})

    if resolved['taxpayer_type'] != 'small_scale':
        facts = compute_vat_declaration_facts(db, cmd.account_id, cmd.period, resolved)
        _move, prior_amount = _active_vat_transfer(db, cmd.account_id, cmd.period)
        target = max(Decimal(0), facts['vat_result'].tax_payable)
        if prior_amount != target:
            _require_open_revision_voucher(db, cmd.account_id, resolved['period_end'])
    tax_intent_effects(cmd, db)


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
        _, prior_move, needs_post, needs_reverse, _, _, _ = tax_intent_effects(cmd, db)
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

_ANNUAL_PERIOD_PATTERN = re.compile(r"^\d{4}$")

# 官方可选金额字段的展示名：缺项标注与核验说明用中文，英文字段名留在 data 供程序判断
_OFFICIAL_FIELD_LABELS = {
    "actual_tax_payable": "实际应纳所得税额",
    "declared_prepaid_cumulative": "本年累计已预缴所得税额",
    "reduction_amount": "减免所得税额",
    "tax_supplement": "应补（退）所得税额",
}


def _fact_or_none(value) -> Optional[Decimal]:
    """官方申报事实列的入库形态：传了按分量化保存，没传保持 None（缺项待核）。

    0 是金额值不是空值；缺值不写「看起来中性」的默认值（G-40）。
    """
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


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


# 覆盖差异的比对列：官方申报事实的五列（行次写进 label，用户对着一说就认得）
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


def _income_tax_incoming_facts(source) -> dict:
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


def _income_digest(cmd):
    return request_digest({**_income_tax_incoming_facts(cmd), 'period': cmd.period, 'form_version': cmd.form_version,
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
    incoming = _income_tax_incoming_facts(cmd)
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
        incoming = _income_tax_incoming_facts(cmd)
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
        _require_open_revision_voucher(db, cmd.account_id, vat.period_end)
    tax_intent_effects(cmd, db)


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
        _, prior_move, needs_post, needs_reverse, _, _, _ = tax_intent_effects(cmd, db)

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
