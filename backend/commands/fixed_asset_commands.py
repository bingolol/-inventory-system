"""固定资产 Command + Handler

原 routers/fixed_assets.py 中直接调用 FixedAssetEngine 的折旧/处置端点下沉到本模块，
router 只负责 HTTP 解析 + dispatch。
"""

from utils.dataclass_compat import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

import models
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from crud.base import log_op
from engine_fixed_asset import FixedAssetEngine
from errors import BusinessError, ErrorCode
from finance_integration import reverse_journal
from lineage import derives, reads, writes
from operation_result import OperationType, EntityType, OperationResult
from utils.price import zero_if_absent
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


@register(DepreciateFixedAsset)
class DepreciateFixedAssetHandler(CommandHandler):
    # FixedAssetDepreciation / FixedAsset 字段由 FixedAssetEngine 写入，
    # 已在 engine_fixed_asset.py 声明；Handler 仅做编排，不再重复声明。
    def handle(self, cmd: DepreciateFixedAsset, db: Any) -> Any:
        _validate_depreciation_period(cmd.period)
        eng = FixedAssetEngine(db, cmd.account_id)
        dep = eng.record_depreciation(cmd.asset_id, cmd.period)
        if dep is None:
            return {"message": "无需计提（已提足或不在计提期）", "depreciation_id": None}
        return {
            "message": f"折旧计提成功: {dep.amount_l2}",
            "depreciation_id": dep.id,
            "amount": str(dep.amount_l2),
        }


# ═══════════════════════════════════════════════════════════
# 2. BatchDepreciateFixedAssets — 批量计提折旧
# ═══════════════════════════════════════════════════════════

@dataclass
class BatchDepreciateFixedAssets(Command):
    business_date_field = _depreciation_business_date
    period_closed_action = "重复折旧"
    period: str = ""           # YYYY-MM


@register(BatchDepreciateFixedAssets)
class BatchDepreciateFixedAssetsHandler(CommandHandler):
    # 批量折旧统一走 FinanceOrchestrator，由 orchestrator 分发到 FixedAssetEngine。
    def handle(self, cmd: BatchDepreciateFixedAssets, db: Any) -> Any:
        _validate_depreciation_period(cmd.period)
        from finance_orchestrator import FinanceOrchestrator
        results = FinanceOrchestrator(db, cmd.account_id).batch_depreciate(cmd.period)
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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    asset_id: int = 0
    disposal_price: Decimal
    disposal_date: str = ""            # YYYY-MM-DD
    bank_account_id: Optional[int] = None


@register(DisposeFixedAsset)
class DisposeFixedAssetHandler(CommandHandler):
    # 处置字段由 FixedAssetEngine.record_disposal 写入，引擎已声明 @writes。
    def handle(self, cmd: DisposeFixedAsset, db: Any) -> Any:
        parsed_date = None
        if cmd.disposal_date:
            try:
                parsed_date = datetime.strptime(cmd.disposal_date, "%Y-%m-%d").date()
            except ValueError:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": f"disposal_date 格式错误: {cmd.disposal_date}，应为 YYYY-MM-DD"}
                )

        eng = FixedAssetEngine(db, cmd.account_id)
        eng.record_disposal(
            cmd.asset_id,
            cmd.disposal_price,
            disposal_date=parsed_date,
            bank_account_id=cmd.bank_account_id,
        )
        return {"message": "固定资产已处置"}


# ═══════════════════════════════════════════════════════════
# 4. ReverseDepreciation — 冲红单次折旧计提
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseDepreciation(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """冲红指定资产指定期间的折旧计提

    安全约束：
    - 资产状态为"已报废"或"已冲红"时拒绝冲红
    - 已处置的资产折旧不可冲回
    - 凭证冲红后，FixedAssetDepreciation 记录保留（审计追溯），标记 is_reversed=True
    """
    asset_id: int = 0
    period: str = ""               # YYYY-MM
    depreciation_id: Optional[int] = None   # 指定具体折旧记录 id（多笔时使用）


@register(ReverseDepreciation)
class ReverseDepreciationHandler(CommandHandler):
    @reads(models.FixedAssetDepreciation.amount_l2)
    @derives(models.FixedAsset.accumulated_depreciation_l4,
             from_fields=[models.FixedAssetDepreciation.amount_l2])
    def handle(self, cmd: ReverseDepreciation, db: Any) -> Any:
        account_id = cmd.account_id

        # 1. 校验资产状态
        asset = db.query(models.FixedAsset).filter(
            models.FixedAsset.id == cmd.asset_id,
            models.FixedAsset.account_id == account_id,
        ).first()
        if not asset:
            raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND, data={"asset_id": cmd.asset_id})
        if asset.status in ("已报废", "已冲红"):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"资产 #{cmd.asset_id} 状态为 {asset.status}，禁止冲红折旧"},
                ai_instruction="STOP_RETRYING. 已处置/已冲红资产的折旧不可冲回。",
            )

        # 2. 定位折旧记录
        from models_finance import FixedAssetDepreciation
        dep_q = db.query(FixedAssetDepreciation).filter(
            FixedAssetDepreciation.asset_id == cmd.asset_id,
        )
        if cmd.depreciation_id:
            dep_q = dep_q.filter(FixedAssetDepreciation.id == cmd.depreciation_id)
        else:
            dep_q = dep_q.filter(FixedAssetDepreciation.period == cmd.period)
        dep = dep_q.order_by(FixedAssetDepreciation.id.desc()).first()
        if not dep:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                
                data={**{"asset_id": cmd.asset_id, "period": cmd.period}, "details": f"未找到资产 #{cmd.asset_id} 期间 {cmd.period} 的折旧记录"},
            )

        # 3. 冲红凭证（source_model="fixed_asset_depreciation", source_id=dep.id）
        move = reverse_journal(db, account_id, EntityType.FIXED_ASSET_DEPRECIATION.value, dep.id, force=True)
        if not move:
            return {"message": "无原折旧凭证可冲红（可能已冲红）", "depreciation_id": dep.id}

        # 4. 回退累计折旧余额（FixedAsset.accumulated_depreciation_l4 是 L4 派生字段）
        # A 类（§2.9）：从未折旧的资产 accumulated_depreciation_l4 的 NULL 会计上就是 0
        asset.accumulated_depreciation_l4 = zero_if_absent(asset.accumulated_depreciation_l4) - dep.amount_l2

        log_op(db, account_id, "reverse", EntityType.DEPRECIATION.value, dep.id,
               f"冲红折旧: 资产#{cmd.asset_id} 期间{cmd.period} 金额{dep.amount_l2}",
               operator=cmd.operator)

        return OperationResult(
            operation=OperationType.DELETE,
            entity_type=EntityType.DEPRECIATION,
            entity_id=dep.id,
            summary=f"折旧冲红成功，资产 #{cmd.asset_id} 期间 {cmd.period} 金额 {dep.amount_l2}",
            ai_hint="折旧已冲红，累计折旧已回退。",
            data={"asset_id": cmd.asset_id, "period": cmd.period, "amount": str(dep.amount_l2)},changes={}, success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 5. ReverseAssetDisposal — 冲红资产处置
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseAssetDisposal(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """冲红固定资产处置（恢复资产卡片为在用状态）

    安全约束：
    - 资产必须处于"已报废"状态（处置后才能冲回）
    - "已冲红"状态拒绝重复冲回
    - 凭证冲红后，资产卡片恢复为"在用"
    - 处置冲红不回滚处置期间的折旧（如需调整折旧请用 ReverseDepreciation）
    """
    asset_id: int = 0


@register(ReverseAssetDisposal)
class ReverseAssetDisposalHandler(CommandHandler):
    def handle(self, cmd: ReverseAssetDisposal, db: Any) -> Any:
        account_id = cmd.account_id

        asset = db.query(models.FixedAsset).filter(
            models.FixedAsset.id == cmd.asset_id,
            models.FixedAsset.account_id == account_id,
        ).first()
        if not asset:
            raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND, data={"asset_id": cmd.asset_id})

        if asset.status == "已冲红":
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"资产 #{cmd.asset_id} 已被冲红（发票级冲红），不可重复操作"},
                ai_instruction="STOP_RETRYING. 已冲红资产不可重复冲回。",
            )
        if asset.status != "已报废":
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"资产 #{cmd.asset_id} 状态为 {asset.status}，仅'已报废'状态可冲红处置"},
                ai_instruction="STOP_RETRYING. 仅已报废资产的处置可冲回。",
            )

        # 冲红处置凭证（source_model="fixed_asset_disposal", source_id=asset_id）
        move = reverse_journal(db, account_id, EntityType.FIXED_ASSET_DISPOSAL.value, cmd.asset_id, force=True)
        if not move:
            return {"message": "无原处置凭证可冲红（可能已冲红）", "asset_id": cmd.asset_id}

        # 恢复资产状态（FixedAsset 模型无处置日期/价格字段，仅状态标记）
        asset.status = "在用"

        log_op(db, account_id, "reverse", EntityType.ASSET_DISPOSAL.value, cmd.asset_id,
               f"冲红资产处置: 资产#{cmd.asset_id} 恢复在用",
               operator=cmd.operator)

        return OperationResult(
            operation=OperationType.DELETE,
            entity_type=EntityType.ASSET_DISPOSAL,
            entity_id=cmd.asset_id,
            summary=f"资产处置冲红成功，资产 #{cmd.asset_id} 恢复为在用",
            ai_hint="处置已冲红，资产恢复在用状态。如需调整折旧请单独调用 ReverseDepreciation。",
            data={"asset_id": cmd.asset_id, "status": "在用"},changes={}, success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 5. CreateFixedAssetWithJournal — 建卡 + 过账（命令层唯一入口）
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateFixedAssetWithJournal(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """固定资产建卡并过账：建卡、价税分离、凭证参数拼装与 post_journal 都在命令层。

    展示层（routers/fixed_assets）只 dispatch，不得直调过账原语——
    否则命令层上的校验、幂等与审计对这条写入不生效。
    """
    data: Any = None
    advancer_name: str = ""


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


@register(CreateFixedAssetWithJournal)
class CreateFixedAssetWithJournalHandler(CommandHandler):
    def handle(self, cmd: CreateFixedAssetWithJournal, db: Any) -> Any:
        import crud
        from finance_integration import post_journal
        from services.personal_advance_link import create_linked_asset_advance
        from utils.price import tax_from_rate, with_tax_from

        data = cmd.data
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
        asset = crud.create_fixed_asset(db, cmd.account_id, data, operator=cmd.operator)
        # 价税分离：一般纳税人传 tax_rate > 0 时，engine_journal 会拆出 222102 进项税
        tax_amount = tax_from_rate(data.original_value, data.tax_rate)
        journal_source = {
            "asset_id": asset.id,
            "original_value": data.original_value,
            "date": data.start_date,
            "source_model": EntityType.FIXED_ASSET.value,
            "source_id": asset.id,
            "payment_method": data.payment_method,
        }
        if data.payment_method == "private_advance":
            journal_source["amount_with_tax"] = with_tax_from(data.original_value, tax_amount)
        else:
            # 无供应商字段的直接路由按资产本身挂往来，付款结算沿同资产往来核销
            journal_source["partner_id"] = asset.id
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
        post_journal(db, cmd.account_id, EntityType.FIXED_ASSET_PURCHASE.value, journal_source)
        if data.payment_method == "private_advance":
            # 明细不单独过账：2241 负债由资产凭证承载，明细负责按人偿还台账
            create_linked_asset_advance(db, cmd.account_id, asset, advancer_name=advancer_name)
        db.flush()
        log_op(db, cmd.account_id, "create", EntityType.FIXED_ASSET.value, asset.id,
               f"创建固定资产并过账: {asset.name}", operator=cmd.operator)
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
DEPRECIATION_PARAMS = {"original_value", "salvage_rate", "useful_life",
                       "depreciation_method", "start_date"}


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
    @writes(models.FixedAsset.original_value_l1)
    @writes(models.FixedAsset.salvage_rate_l3)
    @writes(models.FixedAsset.useful_life_l3)
    @writes(models.FixedAsset.depreciation_method_l3)
    @writes(models.FixedAsset.start_date_l1)
    def handle(self, cmd: UpdateFixedAsset, db: Any) -> Any:
        changes = dict(cmd.changes or {})
        asset = db.query(models.FixedAsset).filter(
            models.FixedAsset.id == cmd.asset_id,
            models.FixedAsset.account_id == cmd.account_id,
        ).one()

        parsed_changes = dict(changes)
        raw_start = parsed_changes.get("start_date")
        if raw_start and not isinstance(raw_start, date):
            parsed_changes["start_date"] = datetime.strptime(
                str(raw_start), "%Y-%m-%d").date()

        # 记下改了什么（旧值 → 新值）；审计记录是这张卡变更的唯一痕迹
        notes = []
        for field_name, value in parsed_changes.items():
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
