"""固定资产 Command + Handler

原 routers/fixed_assets.py 中直接调用 FixedAssetEngine 的折旧/处置端点下沉到本模块，
router 只负责 HTTP 解析 + dispatch。
"""

from utils.dataclass_compat import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

import models
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, dispatch, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_batch4_master import BATCH4_MASTER_IMPACT
from commands.impact_asset_disposal import ASSET_DISPOSAL_IMPACT, validate_disposal
from commands.impact_readonly import READONLY_MUTATION_IMPACT
from commands.impact_asset_depreciation import DEPRECIATION_IMPACT, BATCH_DEPRECIATION_IMPACT, batch_targets
from commands.impact_asset_purchase import ASSET_PURCHASE_IMPACT
from commands.impact_asset_purchase_reverse import ASSET_PURCHASE_REVERSE_IMPACT, reverse_actual_purchase, validate_actual_purchase_reversal
from engine_fixed_asset import FixedAssetEngine
from domain.fixed_asset_disposal import parse_disposal_date
from enums import ACTIVE_ASSET_STATUSES
from errors import BusinessError, ErrorCode
from lineage import writes
from operation_result import EntityType
from utils.period import period_end_date, validate_period


def _depreciation_business_date(cmd, _db):
    try:
        return period_end_date(cmd.period)
    except (TypeError, ValueError):
        return None


def _validate_depreciation_period(period: str) -> None:
    try:
        validate_period(period)
    except (TypeError, ValueError):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"计提期间格式错误: {period}，应为 YYYY-MM"},
        ) from None



# ═══════════════════════════════════════════════════════════
# 1. DepreciateFixedAsset — 计提单个固定资产折旧
# ═══════════════════════════════════════════════════════════

@dataclass
class DepreciateFixedAsset(Command):
    business_date_field = _depreciation_business_date
    asset_id: int = 0
    period: str = ""           # YYYY-MM
    contract = CommandContract(
        impact=DEPRECIATION_IMPACT,
        validation=(ValidationCheck("depreciation_period", lambda cmd, db: _validate_depreciation_period(cmd.period)),),
        audit=lambda cmd, db, result: () if result.get("replayed") or result["depreciation_id"] is None else (
            AuditRecord(operation="create", entity_type=EntityType.DEPRECIATION.value,
                        entity_id=result["depreciation_id"],
                        detail=f"固定资产#{cmd.asset_id}计提折旧 {cmd.period} 金额{result['amount']}"),),
    )


@register(DepreciateFixedAsset)
class DepreciateFixedAssetHandler(CommandHandler):
    # FixedAssetDepreciation / FixedAsset 字段由 FixedAssetEngine 写入，
    # 已在 engine_fixed_asset.py 声明；Handler 仅做编排，不再重复声明。
    def handle(self, cmd: DepreciateFixedAsset, db: Any) -> Any:
        _validate_depreciation_period(cmd.period)
        eng = FixedAssetEngine(db, cmd.account_id)
        _, previous, _ = eng.prepare_depreciation(cmd.asset_id, cmd.period)
        dep = eng.record_depreciation(cmd.asset_id, cmd.period)
        if dep is None:
            return {"message": "无需计提（已提足或不在计提期）", "depreciation_id": None}
        return {
            "message": f"折旧计提成功: {dep.amount_l2}",
            "depreciation_id": dep.id,
            "amount": str(dep.amount_l2),
            "replayed": previous is not None,
        }


# ═══════════════════════════════════════════════════════════
# 2. BatchDepreciateFixedAssets — 批量计提折旧
# ═══════════════════════════════════════════════════════════

@dataclass
class BatchDepreciateFixedAssets(Command):
    business_date_field = _depreciation_business_date
    period_closed_action = "重复折旧"
    period: str = ""           # YYYY-MM
    contract = CommandContract(
        impact=BATCH_DEPRECIATION_IMPACT,
        validation=(ValidationCheck("depreciation_period", lambda cmd, db: _validate_depreciation_period(cmd.period)),),
        audit=lambda cmd, db, result: (),  # Every actual posting has its own child audit.
    )


@register(BatchDepreciateFixedAssets)
class BatchDepreciateFixedAssetsHandler(CommandHandler):
    def handle(self, cmd: BatchDepreciateFixedAssets, db: Any) -> Any:
        _validate_depreciation_period(cmd.period)
        from finance_orchestrator import FinanceOrchestrator

        def post(asset_id: int) -> dict:
            return dispatch(DepreciateFixedAsset(
                account_id=cmd.account_id, operator=cmd.operator,
                asset_id=asset_id, period=cmd.period,
            ), db)

        results = FinanceOrchestrator(db, cmd.account_id).batch_depreciate(
            cmd.period, targets=batch_targets(db, cmd.account_id, cmd.period), post=post,
        )
        return {
            "message": f"批量折旧完成: {len(results)}项资产已计提",
            "count": len(results),
            "details": [
                {"asset_id": d.asset_id, "period": d.period, "amount": str(d.amount_l2)}
                for d in results
            ],
        }


# ═══════════════════════════════════════════════════════════
# 3. DisposeFixedAsset — 处置固定资产
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class DisposeFixedAsset(Command):
    business_date_field = "disposal_date"
    period_closed_action = "固定资产处置"
    asset_id: int = 0
    disposal_price: Decimal
    disposal_date: str = ""            # YYYY-MM-DD
    bank_account_id: Optional[int] = None
    contract = CommandContract(
        impact=ASSET_DISPOSAL_IMPACT,
        validation=(ValidationCheck("disposal_original_funding_and_date", validate_disposal),),
        audit=lambda cmd, db, result: () if result.get("replayed") else (AuditRecord(
            operation="dispose", entity_type=EntityType.FIXED_ASSET.value, entity_id=cmd.asset_id,
            detail=f"固定资产处置: #{cmd.asset_id}，日期 {cmd.disposal_date}，金额 {cmd.disposal_price}",
            business_source={"model": EntityType.FIXED_ASSET_DISPOSAL.value,
                             "voucher_id": result["voucher_id"],
                             "bank_transaction_id": result["bank_transaction_id"]}),),
    )


@register(DisposeFixedAsset)
class DisposeFixedAssetHandler(CommandHandler):
    # 处置字段由 FixedAssetEngine.record_disposal 写入，引擎已声明 @writes。
    def handle(self, cmd: DisposeFixedAsset, db: Any) -> Any:
        parsed_date = parse_disposal_date(cmd.disposal_date)

        eng = FixedAssetEngine(db, cmd.account_id)
        result = eng.record_disposal(
            cmd.asset_id,
            cmd.disposal_price,
            disposal_date=parsed_date,
            bank_account_id=cmd.bank_account_id,
        )
        return {"message": "固定资产已处置", **result}


# ═══════════════════════════════════════════════════════════
# 4. ReverseDepreciation — 冲红单次折旧计提
# ═══════════════════════════════════════════════════════════

def _reject_unsupported_asset_reversal(cmd, db):
    raise BusinessError(
        code=ErrorCode.READONLY_DATA,
        data={"details": "当前未支持固定资产原业务反向：必须同时核实原资产、原凭证、实际资金及会计期间，"
                         "不得通过通用凭证冲销改变资产与银行事实。"},
        ai_instruction="STOP_RETRYING. 保留原资产、折旧、处置凭证和原银行流水，等待专用原业务反向支持。",
    )


@dataclass
class ReverseDepreciation(Command):
    """Not exposed: original depreciation has no durable reversal fact/state yet."""
    business_date_field = NO_BUSINESS_DATE
    asset_id: int = 0
    period: str = ""
    depreciation_id: Optional[int] = None
    contract = CommandContract(
        impact=READONLY_MUTATION_IMPACT,
        validation=(ValidationCheck("explicitly_unsupported_asset_reverse", _reject_unsupported_asset_reversal),),
        audit=lambda cmd, db, result: (),
    )


@register(ReverseDepreciation)
class ReverseDepreciationHandler(CommandHandler):
    def handle(self, cmd: ReverseDepreciation, db: Any) -> Any:
        return _reject_unsupported_asset_reversal(cmd, db)


@dataclass
class ReverseAssetDisposal(Command):
    """Not exposed: reversing GL alone cannot refund the actual disposal funds."""
    business_date_field = NO_BUSINESS_DATE
    asset_id: int = 0
    contract = CommandContract(
        impact=READONLY_MUTATION_IMPACT,
        validation=(ValidationCheck("explicitly_unsupported_asset_reverse", _reject_unsupported_asset_reversal),),
        audit=lambda cmd, db, result: (),
    )


@register(ReverseAssetDisposal)
class ReverseAssetDisposalHandler(CommandHandler):
    def handle(self, cmd: ReverseAssetDisposal, db: Any) -> Any:
        return _reject_unsupported_asset_reversal(cmd, db)


@dataclass
class CreateFixedAssetWithJournal(Command):
    business_date_field = "data.start_date"  # 原购置凭证实际沿用本字段属期，不能绕过关期闸门
    """固定资产建卡并过账：建卡、价税分离、凭证参数拼装与 post_journal 都在命令层。

    展示层（routers/fixed_assets）只 dispatch，不得直调过账原语——
    否则命令层上的校验、幂等与审计对这条写入不生效。
    """
    data: Any = None
    advancer_name: str = ""
    contract = CommandContract(
        impact=ASSET_PURCHASE_IMPACT,
        validation=(ValidationCheck("asset_purchase_source", lambda cmd, db: asset_purchase_source(cmd, db)),),
        audit=lambda cmd, db, result: (AuditRecord(
            operation="create", entity_type=EntityType.FIXED_ASSET.value, entity_id=result.id,
            detail=f"创建固定资产并过账: {result.name}"),),
    )


def asset_vat_separation(db, account_id, purchase_date, tax_rate):
    """按采购日身份核对是否允许拆进项。税率 0 表示不拆分；不擅自改用户确认的资产原值。"""
    if not tax_rate:
        return False
    from policy.taxpayer_context import context_for_date

    account = db.get(models.Account, account_id)
    profile = context_for_date(db, account, purchase_date)
    if not profile.enable_vat_deduction:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "本账本在采购日不能单列进项税。请按核实的价税合计填资产原值，"
                             "税率填 0（不拆分），本次未建卡。"},
            ai_instruction="STOP_RETRYING. 只在含税总价不清时追问，别猜金额或重复加税。"
                           "按已核实的价税合计传 cost、tax_rate=0，重新预演并核对折旧。",
        )
    return True


def asset_purchase_source(cmd, db, asset_id=None):
    from utils.price import tax_from_rate, with_tax_from
    data = cmd.data
    try:
        start_day = date.fromisoformat(data.start_date)
    except (TypeError, ValueError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"资产启用/入账日期必须是真实 YYYY-MM-DD 日期"}) from exc
    if start_day.isoformat() != data.start_date:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"资产启用/入账日期必须是真实 YYYY-MM-DD 日期"})
    if data.accumulated_depreciation != 0:
        raise BusinessError(code=ErrorCode.READONLY_DATA, data={"details":
            "新购资产累计折旧必须由实际计提生成；历史累计折旧请使用有原始凭证的期初/历史登记，不得伪造成新购。"})
    if data.status not in ACTIVE_ASSET_STATUSES:
        raise BusinessError(code=ErrorCode.READONLY_DATA, data={"details":
            "新购资产不能直接登记为报废或已冲红；通过真实处置及反向流程维护原状态。"})
    advancer_name = (cmd.advancer_name or "").strip()
    if data.payment_method == "private_advance" and not advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付建卡必须明确填写 advancer_name（实际垫付人），不得使用系统默认姓名"},
            ai_instruction="STOP_RETRYING. 请先向用户确认实际垫付人姓名，再提交建卡；不得猜测或使用默认姓名。")
    if data.payment_method != "private_advance" and advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "advancer_name 只在 payment_method=private_advance 时填写"})

    separate_vat = asset_vat_separation(db, cmd.account_id, data.start_date, data.tax_rate)
    # 价税分离：一般纳税人传 tax_rate > 0 时，engine_journal 会拆出 222102 进项税
    tax_amount = tax_from_rate(data.original_value, data.tax_rate)
    journal_source = {
        "asset_id": asset_id,
        "original_value": data.original_value,
        "date": data.start_date,
        "source_model": EntityType.FIXED_ASSET.value,
        "source_id": asset_id,
        "payment_method": data.payment_method,
    }
    if data.payment_method == "private_advance":
        journal_source["amount_with_tax"] = with_tax_from(data.original_value, tax_amount)
    else:
        # 无供应商字段的直接路由按资产本身挂往来，付款结算沿同资产往来核销
        journal_source["partner_id"] = asset_id
        journal_source["partner_type"] = EntityType.FIXED_ASSET.value
    # 进项税是否抵扣是真相源：有税额才可能抵扣，无税额时同样显式给判定，
    # 不让凭证层按缺省值猜「可抵扣」
    journal_source["account_config"] = {"enable_vat_deduction": separate_vat and tax_amount > 0}
    # tax_amount 无条件写入：无税资产（tax_rate=0）也必须显式传 0，
    # 让「确实无税」与「忘了传」区分开。凭证层 _build_asset_purchase 对该键必填，
    # 缺键会抛 FIELD_REQUIRED（G-54）。
    journal_source["tax_amount"] = tax_amount
    if tax_amount > 0:
        journal_source.setdefault("amount_with_tax", with_tax_from(data.original_value, tax_amount))
    return journal_source, advancer_name


@register(CreateFixedAssetWithJournal)
class CreateFixedAssetWithJournalHandler(CommandHandler):
    def handle(self, cmd: CreateFixedAssetWithJournal, db: Any) -> Any:
        import crud
        from finance_integration import post_journal
        from services.personal_advance_link import create_linked_asset_advance

        data = cmd.data
        # validate before allocation, then derive same source with actual identity
        asset_purchase_source(cmd, db)
        asset = crud.create_fixed_asset(db, cmd.account_id, data, operator=cmd.operator, record_audit=False)
        journal_source, advancer_name = asset_purchase_source(cmd, db, asset.id)
        post_journal(db, cmd.account_id, EntityType.FIXED_ASSET_PURCHASE.value, journal_source)
        if data.payment_method == "private_advance":
            # 明细不单独过账：2241 负债由资产凭证承载，明细负责按人偿还台账
            create_linked_asset_advance(db, cmd.account_id, asset, advancer_name=advancer_name)
        db.flush()
        return asset


# ═══════════════════════════════════════════════════════════
# 5. UpdateFixedAsset — 修改资产卡片（不追溯重算已提折旧）
# ═══════════════════════════════════════════════════════════

# 卡片可改字段：接口/schema 用业务名（original_value），ORM 列带层级后缀
# （original_value_l1）。两张名字对上才写得进去——旧实现直接 setattr 业务名，
# 折旧相关字段全落在实例上、没进库，接口还返回 200，等于静默不生效。
CARD_FIELD_COLUMNS = {
    "asset_code": "asset_code",
    "name": "name",
    "category": "category",
    "original_value": "original_value_l1",
    "salvage_rate": "salvage_rate_l3",
    "useful_life": "useful_life_l3",
    "depreciation_method": "depreciation_method_l3",
    "start_date": "start_date_l1",
    "status": "status",
}

# 累计折旧是 L4 派生字段（由 FixedAssetDepreciation 汇总），只能由折旧引擎写：
# 手改会让「账面累计折旧」与「已过账折旧凭证之和」对不上，差额说不出来源。
DERIVED_FIELDS = {"accumulated_depreciation"}

# 改这些字段会影响后续月份折旧额；已提月份不追溯重算
DEPRECIATION_PARAMS = {"salvage_rate", "useful_life", "depreciation_method"}


def _require_known_card_fields(cmd: "UpdateFixedAsset", db: Any) -> None:
    unknown = set(cmd.changes or {}) - set(CARD_FIELD_COLUMNS) - DERIVED_FIELDS
    if unknown:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"资产卡片没有这些字段：{'、'.join(sorted(unknown))}",
                  "unknown_fields": sorted(unknown)},
            ai_instruction="STOP_RETRYING. 只改资产卡片上确实存在的字段。",
        )


def _forbid_derived_writes(cmd: "UpdateFixedAsset", db: Any) -> None:
    hit = set(cmd.changes or {}) & DERIVED_FIELDS
    if hit:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                "累计折旧是派生字段（由各月折旧流水汇总），不能手改；"
                "要改历史折旧请先红冲对应月份的折旧再重新计提。"
            ), "field": sorted(hit)[0]},
            ai_instruction=(
                "STOP_RETRYING. 累计折旧只能由折旧引擎写：红冲该月折旧 "
                "(reverse_depreciation) 后再重新计提，不要直接改累计折旧。"
            ),
        )


def _require_card_values_in_range(cmd: "UpdateFixedAsset", db: Any) -> None:
    """值域与建卡口径一致（建卡 schema 带 ge/le，更新 schema 没带，落到这里判）。"""
    changes = cmd.changes or {}
    if "original_value" in changes:
        original_value = Decimal(str(changes["original_value"]))
        if original_value <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"固定资产原值必须大于 0，收到 {original_value}"},
            )
    if "salvage_rate" in changes:
        salvage_rate = Decimal(str(changes["salvage_rate"]))
        if salvage_rate < 0 or salvage_rate > 1:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": (
                    f"残值率必须在 0–1 之间（如 0.05 表示 5%），收到 {salvage_rate}"
                )},
            )
    if "useful_life" in changes:
        useful_life = int(changes["useful_life"])
        if useful_life <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"使用寿命（月）必须大于 0，收到 {useful_life}"},
            )


def _require_card_start_date_format(cmd: "UpdateFixedAsset", db: Any) -> None:
    raw = (cmd.changes or {}).get("start_date")
    if not raw:
        return
    if isinstance(raw, date):
        return
    try:
        datetime.strptime(str(raw), "%Y-%m-%d")
    except ValueError:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"start_date 格式错误: {raw}，应为 YYYY-MM-DD"},
        ) from None


def _require_card_asset_exists(cmd: "UpdateFixedAsset", db: Any) -> None:
    exists = db.query(models.FixedAsset.id).filter(
        models.FixedAsset.id == cmd.asset_id,
        models.FixedAsset.account_id == cmd.account_id,
    ).first()
    if not exists:
        raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND,
                            data={"asset_id": cmd.asset_id})


def _require_category_change_legal(cmd: "UpdateFixedAsset", db: Any) -> None:
    raw = (cmd.changes or {}).get("category")
    if raw is None:
        return
    from services.asset_category import ensure_fixed_asset_category_change
    asset = db.query(models.FixedAsset).filter(
        models.FixedAsset.id == cmd.asset_id,
        models.FixedAsset.account_id == cmd.account_id,
    ).first()
    if asset is None:
        return
    ensure_fixed_asset_category_change(stored_category=asset.category,
                                       incoming_category=raw)


@dataclass
class UpdateFixedAsset(Command):
    business_date_field = NO_BUSINESS_DATE  # 改卡片参数不产生业务期间归属
    asset_id: int = 0
    # 只带用户实际要改的字段（PATCH 语义）；键名用接口字段名
    changes: Any = None

    contract = CommandContract(
        impact=BATCH4_MASTER_IMPACT,
        validation=(
            ValidationCheck("card_fields_known", _require_known_card_fields),
            ValidationCheck("accumulated_depreciation_readonly", _forbid_derived_writes),
            ValidationCheck("card_values_in_range", _require_card_values_in_range),
            ValidationCheck("card_start_date_format", _require_card_start_date_format),
            ValidationCheck("card_asset_exists", _require_card_asset_exists),
            ValidationCheck("card_category_change_legal", _require_category_change_legal),
        ),
        audit=lambda cmd, db, result: () if not result["notes"] else (
            AuditRecord(
                operation="update",
                entity_type=EntityType.FIXED_ASSET.value,
                entity_id=result["asset_id"],
                detail=result["audit_detail"],
            ),
        ),
    )


@register(UpdateFixedAsset)
class UpdateFixedAssetHandler(CommandHandler):
    # 只声明带层级后缀的真相源字段；asset_code/name/category/status 是没有层级
    # 后缀的描述性列，lineage 不接受声明（写它们不改变任何数字的来源）。
    @writes(models.FixedAsset.salvage_rate_l3)
    @writes(models.FixedAsset.useful_life_l3)
    @writes(models.FixedAsset.depreciation_method_l3)
    def handle(self, cmd: UpdateFixedAsset, db: Any) -> Any:
        changes = dict(cmd.changes or {})
        asset = db.query(models.FixedAsset).filter(
            models.FixedAsset.id == cmd.asset_id,
            models.FixedAsset.account_id == cmd.account_id,
        ).one()

        if set(changes) & {"original_value", "start_date", "status"} or asset.status not in ACTIVE_ASSET_STATUSES:
            raise BusinessError(
                code=ErrorCode.READONLY_DATA,
                data={"details": "资产已入账，不能修改购入原值、启用日期或手改处置状态。退出请走处置流程。"},
                ai_instruction="STOP_RETRYING. 原始购入事实和已退出资产不可改写。",
            )

        # 记下改了什么（旧值 → 新值）；审计记录是这张卡变更的唯一痕迹
        notes = []
        for field_name, value in changes.items():
            column = CARD_FIELD_COLUMNS[field_name]
            before = getattr(asset, column)
            if str(before) == str(value):
                continue
            setattr(asset, column, value)
            notes.append(f"{field_name} {before} → {value}")
        db.flush()

        detail = f"更新固定资产: {asset.name}"
        if notes:
            detail += "（" + "；".join(notes) + "）"
        if set(changes) & DEPRECIATION_PARAMS:
            detail += "（仅影响后续期间计提，已提月份不追溯重算）"
        return {"asset_id": asset.id, "name": asset.name, "notes": notes,
                "audit_detail": detail}


@dataclass
class ReverseFixedAssetPurchase(Command):
    """Internal full original acquisition reversal from the actual red invoice."""
    business_date_field = "reversal_date"
    asset_id: int = 0
    reversal_date: Optional[date] = None
    contract = CommandContract(
        impact=ASSET_PURCHASE_REVERSE_IMPACT,
        validation=(ValidationCheck("actual_red_invoice_asset_original",validate_actual_purchase_reversal),),
        audit=lambda cmd, db, result: (AuditRecord(operation="reverse", entity_type=EntityType.FIXED_ASSET.value,
            entity_id=result["asset_id"], detail="同账完整红票反向固定资产原购置凭证"),),
    )


@register(ReverseFixedAssetPurchase)
class ReverseFixedAssetPurchaseHandler(CommandHandler):
    def handle(self, cmd: ReverseFixedAssetPurchase, db: Any) -> Any:
        return reverse_actual_purchase(cmd, db)
