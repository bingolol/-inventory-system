"""项目领用与成本归集命令（#165 / ADR-0007 主链路时点 2a/2b/2c）。

- 项目主档创建（#183）：同账套 name 唯一，重名走 PROJECT_NAME_DUPLICATE 明确拒绝。
- 硬件领用：InventoryEngine.outbound 出库，成本取 StockMove.total_cost_l2 移动加权（BR-7），
  凭证 借 4001 生产成本 / 贷出库存货科目（1403/1405，取自采购分类真相源）。
- 外包/人工：不经过存货，付款即挂 ProjectCostEntry 并过 借 4001 / 贷付款通道；
  代扣劳务报酬个税另起一行贷 222108，起征点由用户按主管税务机关口径给出。
- 个人垫付通道（#167）：垫付单已过 借 4001/贷 2241，归集行引用它的凭证，
  金额与凭证号都从那张垫付单取，同一笔支出不过第二遍账。
- 无票硬件（#290）：没有发票、没有采购单、没有存货数量账的历史硬件支出，只能在项目成本里
  关联已有的 4001 垫付单；这条线必须带「明细及票据待核」说明，且不允许借用外包服务/人工类型。
- 防双重结转护栏二：sale_order/费用来源禁止被归集引用；同一来源重复归集返回原记录错误。
"""

from __future__ import annotations

from utils.dataclass_compat import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Any, Optional

import models
from account_codes import ACCOUNTS_PAYABLE, INVENTORY_ACCOUNT_CODES, OTHER_PAYABLES, PRODUCTION_COST
from commands import idempotency
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_batch4_master import BATCH4_MASTER_IMPACT
from commands.impact_project_labor import PROJECT_LABOR_IMPACT, actual_labor
from commands.impact_project_issue import PROJECT_ISSUE_IMPACT
from commands.impact_project_cost import PROJECT_COST_IMPACT
from crud.base import log_op
from domain.project_cost import (
    PENDING_DETAILS_CAVEAT, missing_pending_details, needs_pending_details,
    pending_details_text,
)
from engine_bank import BankEngine
from engine_inventory import InventoryEngine
from enums import (
    LABOR_ENGAGEMENT_VALUES,
    FlowBusinessKind,
    OrderStatus,
    PROJECT_COST_CHANNEL_CREDIT_ACCOUNTS,
    PROJECT_COST_CHANNEL_VALUES,
    PROJECT_COST_FORBIDDEN_SOURCE_TYPES,
    PROJECT_COST_SELF_POSTED_SOURCES,
    LaborEngagement,
    ProjectCostChannel,
    ProjectCostEntryType,
    ProjectStatus,
)
from errors import BusinessError, ErrorCode, legal_values_text
from finance_integration import post_journal
from lineage import reads, writes
from operation_result import EntityType, OperationResult, OperationType
from schemas.project import ProjectCostEntryCreate, ProjectCreate, ProjectIssueCreate, ProjectLaborConfirm
from services.business_facts import record_fact
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from models import AccountMove, PersonalAdvance, ProjectCostEntry, StockMove

_SOURCE_LABELS = {
    EntityType.SALE_ORDER.value: "销售单",
    f"{EntityType.SALE_ORDER.value}_reversal": "销售单冲红",
    EntityType.SALE_RETURN.value: "销售退货单",
    EntityType.EXPENSE.value: "费用单",
    EntityType.PERSONAL_ADVANCE.value: "个人垫付单",
}


def _source_label(source_type: str, source_id: int) -> str:
    return f"{_SOURCE_LABELS.get(source_type, source_type)} #{source_id}"


def _require_project_exists(cmd, db: Any) -> None:
    """校验项目存在且属于本账本；不判状态（关闭的项目也要能改回来）。"""
    project = db.query(models.Project.id).filter(
        models.Project.id == cmd.project_id,
        models.Project.account_id == cmd.account_id,
    ).first()
    if project is None:
        raise BusinessError(code=ErrorCode.PROJECT_NOT_FOUND,
                            data={"project_id": cmd.project_id})


def _get_project(db: Any, account_id: int, project_id: int) -> models.Project:
    project = db.query(models.Project).filter(
        models.Project.id == project_id,
        models.Project.account_id == account_id,
    ).first()
    if project is None:
        raise BusinessError(code=ErrorCode.PROJECT_NOT_FOUND,
                            data={"project_id": project_id})
    if project.status != ProjectStatus.ACTIVE:
        raise BusinessError(code=ErrorCode.PROJECT_CLOSED_FOR_ISSUE,
                            data={"project_name": project.name, "status": project.status})
    return project


def _issue_inventory_account_code(db: Any, account_id: int, product_id: int) -> str:
    """从采购分类真相源取该商品入库时使用的存货科目；缺失就拒绝，不猜 1405。"""
    codes = {
        row[0] for row in db.query(models.PurchaseOrder.inventory_account_code_l3).join(
            models.PurchaseItem, models.PurchaseItem.order_id == models.PurchaseOrder.id,
        ).filter(
            models.PurchaseOrder.account_id == account_id,
            models.PurchaseItem.product_id == product_id,
            models.PurchaseOrder.status == OrderStatus.COMPLETED,
            models.PurchaseOrder.inventory_account_code_l3.isnot(None),
        ).distinct().all()
    }
    if not codes:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={
                "field": "PurchaseOrder.inventory_account_code_l3",
                "field_label": "采购存货科目",
                "product_id": product_id,
            },
            ai_instruction=(
                "STOP_RETRYING. 该商品没有可用的采购分类（1403/1405），不得默认按 1405 记账；"
                "请先核对并补齐采购单的 inventory_account_code 后再领用。"
            ),
        )
    if len(codes) > 1 or next(iter(codes)) not in INVENTORY_ACCOUNT_CODES:
        raise BusinessError(code=ErrorCode.INTAKE_CLASSIFICATION_CONFLICT)
    return next(iter(codes))


def _production_cost_changes(amount: Decimal, credit_code: str, voucher_id: int) -> dict:
    return {
        "production_cost": {"amount": f"+{amount}"},
        "credit_account_code": credit_code,
        "voucher_ref": voucher_id,
    }


def _normalize_idempotency_key(raw: Any) -> str | None:
    return idempotency.normalize_key(raw)


def find_advance_collections(db: Any, account_id: int, advance_id: int) -> list:
    """引用这张个人垫付单的归集行（垫付单冲红前的共用查询，#167）。

    归集行沿用垫付单 借 4001/贷 2241 的凭证：垫付单被冲红会把 4001 冲走，
    归集行却仍计未结转，台账与总账当场脱节，所以那条线必须先问这里。
    """
    return db.query(models.ProjectCostEntry).filter(
        models.ProjectCostEntry.account_id == account_id,
        models.ProjectCostEntry.source_type == EntityType.PERSONAL_ADVANCE.value,
        models.ProjectCostEntry.source_id == advance_id,
    ).order_by(models.ProjectCostEntry.id).all()


def _find_idempotent_entry(db: Any, account_id: int, idempotency_key: str | None):
    """按 (账本, 幂等键) 查已存在的归集行；命中返回首次记录，未命中返回 None。"""
    if not idempotency_key:
        return None
    return db.query(models.ProjectCostEntry).filter(
        models.ProjectCostEntry.account_id == account_id,
        models.ProjectCostEntry.idempotency_key == idempotency_key,
    ).first()


def matching_project_issue(db: Any, account_id: int, data: ProjectIssueCreate):
    """仅同账本、同原始事实才是重试。核对已过账来源，不按当前库存重算。"""
    key = _normalize_idempotency_key(data.idempotency_key)
    entry = _find_idempotent_entry(db, account_id, key)
    if entry is None:
        return None

    move = None
    if (entry.entry_type == ProjectCostEntryType.ISSUE_MATERIALS
            and entry.source_type == EntityType.PROJECT_ISSUE.value
            and entry.project_id == data.project_id and (entry.notes or "") == data.notes):
        from finance_integration import get_existing_ledger_id

        move = db.query(StockMove).join(
            AccountMove, AccountMove.source_id == StockMove.source_id,
        ).filter(
            AccountMove.id == entry.voucher_ref,
            AccountMove.ledger_id == get_existing_ledger_id(db, account_id),
            AccountMove.source_type == EntityType.PROJECT_ISSUE.value,
            AccountMove.state == "posted",
            AccountMove.date_l1 == data.issue_date,
            StockMove.account_id == account_id,
            StockMove.id == entry.source_id,
            StockMove.source_type == EntityType.PROJECT_ISSUE.value,
            StockMove.source_id == entry.id,
        ).first()
    if (move is None or move.product_id != data.product_id
            or move.quantity_l1 != -data.quantity or move.move_date_l1 is None
            or move.move_date_l1.date() != data.issue_date):
        project_name = db.query(models.Project.name).filter(
            models.Project.account_id == account_id,
            models.Project.id == entry.project_id,
        ).scalar()
        label = f"「{project_name}」" if project_name else f"项目 #{entry.project_id}"
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"entry_id": entry.id, "project_id": entry.project_id,
                  "details": f"已有{label}成本记录 #{entry.id}，"
                             "未能匹配本次领用。本次未更正，也未再次出库。"},
            ai_instruction=("STOP_RETRYING. 先核对原项目台账和凭证，同一笔改口不要换键另记。"
                            "如需更正，先核实原记录和可用的更正方式。"),
        )
    return entry


def _replay_idempotent_result(db: Any, entry, project) -> dict:
    """#165 重试护栏：同 idempotency_key 重发返回首次结果，不新增归集行、不二次出库、不二次过账。"""
    amount = _d(entry.amount_l1)
    return OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.PROJECT_COST_ENTRY,
        entity_id=entry.id,
        summary=(
            f"项目「{project.name}」归集行 #{entry.id} 已存在（幂等键命中），"
            f"沿用首次结果，未重复出库或过账"
        ),
        ai_hint=(
            "检测到相同 idempotency_key 的归集行已入账；本次为重复提交，"
            "系统返回首次结果，未新增归集行、未二次出库、未二次过账。"
        ),
        data={
            "entry_id": entry.id,
            "project_id": entry.project_id,
            "entry_type": entry.entry_type,
            "amount": amount,
            "source_type": entry.source_type,
            "source_id": entry.source_id,
            "voucher_ref": entry.voucher_ref,
            "idempotent_replay": True,
        },
        changes={
            "production_cost": {"amount": f"+{amount}"},
            "voucher_ref": entry.voucher_ref,
            "idempotent_replay": True,
        },success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 0. CreateProject — 项目主档创建（#183）
# ═══════════════════════════════════════════════════════════

def _require_project_name_available(cmd, db):
    existing = db.query(models.Project).filter(
        models.Project.account_id == cmd.account_id,
        models.Project.name == cmd.data.name,
    ).first()
    if existing is not None:
        # 重名明确拒绝（表上 uix_project_account_name）：不静默改名、不加后缀
        raise BusinessError(
            code=ErrorCode.PROJECT_NAME_DUPLICATE,
            data={"project_name": existing.name,
                  "existing_project_id": existing.id,
                  "existing_status": existing.status},
        )


@dataclass
class CreateProject(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ProjectCreate = None
    contract = CommandContract(
        impact=BATCH4_MASTER_IMPACT,
        validation=(ValidationCheck("project_name_available", _require_project_name_available),),
        audit=lambda cmd, db, result: (
            AuditRecord(operation="create", entity_type=EntityType.PROJECT.value,
                        entity_id=result["data"]["id"],
                        detail=f"创建项目：「{result['data']['name']}」（状态 {result['data']['status']}）"),),
    )


@register(CreateProject)
class CreateProjectHandler(CommandHandler):
    def handle(self, cmd: CreateProject, db: Any) -> Any:
        data = cmd.data
        project = models.Project(
            account_id=cmd.account_id,
            name=data.name,
            status=data.status,
        )
        db.add(project)
        db.flush()

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PROJECT,
            entity_id=project.id,
            summary=f"创建项目「{project.name}」成功（状态 {project.status}）",
            ai_hint=(
                "项目主档已创建，可继续走 create_project_issue 领用、"
                "create_project_cost_entry 归集、transfer_project_cost 结转；"
                "同账套内项目名唯一，重名会被拒绝。"
            ),
            data={
                "id": project.id,
                "name": project.name,
                "status": project.status,
                "created_at": project.created_at.isoformat() if project.created_at else None,
            },changes={}, success=True).to_dict()


@dataclass
class UpdateProject(Command):
    """项目主档更新（改名 / 改状态）。

    改名仍受同账套唯一约束（表上 uix_project_account_name）：撞名明确拒绝，
    不自动加后缀。状态切换只改主档标记，不动已归集行与已结转凭证。
    """

    business_date_field = NO_BUSINESS_DATE  # 主数据维护，无业务日期
    project_id: int = 0
    name: Optional[str] = None
    status: Optional[str] = None

    contract = CommandContract(
        impact=BATCH4_MASTER_IMPACT,
        validation=(
            ValidationCheck("target_exists", _require_project_exists),
        ),
        # 不声明幂等键：更新是「改到目标状态」，重复提交得到同一结果，
        # 没有「同键返回首次结果」的语义需要兑现；声明了就必须实现重放钩子。
        idempotency=None,
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="update",
                entity_type=EntityType.PROJECT.value,
                entity_id=result["data"]["id"],
                detail=f"更新项目「{result['data']['name']}」（状态 {result['data']['status']}）",
            ),
        ),
    )


@register(UpdateProject)
class UpdateProjectHandler(CommandHandler):
    def handle(self, cmd: UpdateProject, db: Any) -> Any:
        project = db.query(models.Project).filter(
            models.Project.account_id == cmd.account_id,
            models.Project.id == cmd.project_id,
        ).first()
        if project is None:
            raise BusinessError(code=ErrorCode.PROJECT_NOT_FOUND,
                                data={"project_id": cmd.project_id})

        if cmd.name is not None and cmd.name != project.name:
            conflict = db.query(models.Project).filter(
                models.Project.account_id == cmd.account_id,
                models.Project.name == cmd.name,
                models.Project.id != project.id,
            ).first()
            if conflict is not None:
                raise BusinessError(
                    code=ErrorCode.PROJECT_NAME_DUPLICATE,
                    data={"project_name": conflict.name,
                          "existing_project_id": conflict.id,
                          "existing_status": conflict.status},
                )
            project.name = cmd.name

        if cmd.status is not None:
            project.status = cmd.status

        db.flush()
        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.PROJECT,
            entity_id=project.id,
            summary=f"更新项目「{project.name}」成功（状态 {project.status}）",
            ai_hint=(
                "项目主档已更新；已归集的成本行与已结转凭证不受影响。"
                "关闭项目（status=closed）后不能再挂新的归集行。"
            ),
            data={
                "id": project.id,
                "name": project.name,
                "status": project.status,
            },
            changes={}, success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 1. CreateProjectIssue — 硬件领用出库（时点 2a）
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateProjectIssue(Command):
    data: ProjectIssueCreate = None

    # 领用入账的业务日期；期间已月结由派发闸门统一拦（PERIOD_CLOSED/直接补录）
    business_date_field = "data.issue_date"

    contract = CommandContract(
        impact=PROJECT_ISSUE_IMPACT,
        validation_waiver=(
            "领用校验（项目存在且在办、商品实物与库存充足、渠道与来源不被双重结转）"
            "依赖 handler 已加载的项目与库存状态，且在写库前一次完成；"
            "提到声明单上会重复加载同一批实体。"),
        idempotency=IdempotencyDecl(
            key="data.idempotency_key",
            source="领用输入契约的 idempotency_key：同账本同键且领用事实一致才重放"),
        audit_waiver=(
            "本批只立契约与幂等；领用的 log_op 仍在 handler 内，"
            "文案迁移随审计一族另批进行。"),
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：重试已成功的领用返回首次结果，不被后来的月结拦成 PERIOD_CLOSED。"""
        data = self.data
        if data is None:
            return None
        if not data.idempotency_key:
            return None
        project = db.query(models.Project).filter(
            models.Project.id == data.project_id,
            models.Project.account_id == self.account_id,
        ).first()
        if project is None:
            return None
        existing = matching_project_issue(db, self.account_id, data)
        if existing is not None:
            return _replay_idempotent_result(db, existing, project)
        return None


@register(CreateProjectIssue)
class CreateProjectIssueHandler(CommandHandler):
    # ProjectCostEntry.amount_l1 的字段后缀固定为 L1（C1 模型口径），领用金额虽取自
    # StockMove.total_cost_l2，但 TS05 不允许把 amount_l1 声明成 L2；此处只声明读取真相源。
    @reads(StockMove.total_cost_l2)
    def handle(self, cmd: CreateProjectIssue, db: Any) -> Any:
        data = cmd.data
        project = _get_project(db, cmd.account_id, data.project_id)

        idempotency_key = _normalize_idempotency_key(data.idempotency_key)
        existing = matching_project_issue(db, cmd.account_id, data)
        if existing is not None:
            return _replay_idempotent_result(db, existing, project)

        product = db.query(models.Product).filter(
            models.Product.id == data.product_id,
            models.Product.account_id == cmd.account_id,
        ).first()
        if product is None:
            raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND,
                                data={"product_id": data.product_id})
        if not product.track_inventory_l3:
            raise BusinessError(
                code=ErrorCode.PROJECT_ISSUE_PRODUCT_INVALID,
                data={"product_name": product.name,
                      "reason_label": "track_inventory=False，无数量账与移动加权成本"},
            )

        inventory_account_code = _issue_inventory_account_code(
            db, cmd.account_id, product.id)

        entry = models.ProjectCostEntry(
            account_id=cmd.account_id,
            project_id=project.id,
            entry_type=ProjectCostEntryType.ISSUE_MATERIALS,
            amount_l1=Decimal("0"),
            source_type=EntityType.PROJECT_ISSUE.value,
            idempotency_key=idempotency_key,
            notes=data.notes,
        )
        db.add(entry)
        db.flush()

        InventoryEngine(db).outbound(
            account_id=cmd.account_id,
            product_id=product.id,
            quantity=data.quantity,
            source_type=EntityType.PROJECT_ISSUE.value,
            source_id=entry.id,
            operator=cmd.operator,
            move_date=datetime.combine(data.issue_date, time.min),
        )

        move = db.query(models.StockMove).filter(
            models.StockMove.account_id == cmd.account_id,
            models.StockMove.product_id == product.id,
            models.StockMove.source_type == EntityType.PROJECT_ISSUE.value,
            models.StockMove.source_id == entry.id,
        ).first()
        if move is None or move.total_cost_l2 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "StockMove.total_cost_l2",
                      "field_label": "项目领用出库移动加权成本",
                      "stock_move_id": move.id if move else None},
            )

        amount = Decimal(str(move.total_cost_l2)).quantize(Q2, rounding=ROUND_HALF_UP)
        entry.amount_l1 = amount
        entry.source_type = EntityType.PROJECT_ISSUE.value
        entry.source_id = move.id

        voucher = post_journal(db, cmd.account_id, EntityType.PROJECT_ISSUE, {
            "amount": amount,
            "inventory_account_code": inventory_account_code,
            "date": data.issue_date.isoformat(),
            "source_model": EntityType.PROJECT_ISSUE.value,
            "source_id": entry.id,
        })
        entry.voucher_ref = voucher.id

        log_op(
            db, cmd.account_id, "create", EntityType.PROJECT_COST_ENTRY.value, entry.id,
            f"项目领用：项目「{project.name}」领用 {product.name} × {data.quantity}，"
            f"移动加权成本 {amount}，贷方存货科目 {inventory_account_code}",
            operator=cmd.operator,
        )

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PROJECT_COST_ENTRY,
            entity_id=entry.id,
            summary=(
                f"项目「{project.name}」领用 {product.name} × {data.quantity} 成功，"
                f"归集成本 {amount}"
            ),
            ai_hint=(
                f"已出库并计入 4001 生产成本 {amount}，库存数量同步扣减；"
                f"领用成本取自 StockMove.total_cost_l2，不读 purchase_price。"
            ),
            data={
                "entry_id": entry.id,
                "project_id": project.id,
                "product_id": product.id,
                "quantity": data.quantity,
                "amount": amount,
                "inventory_account_code": inventory_account_code,
                "stock_move_id": move.id,
                "voucher_ref": voucher.id,
            },
            changes=_production_cost_changes(amount, inventory_account_code, voucher.id),success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 2. CreateProjectCostEntry — 外包/人工无票归集行（时点 2b/2c）
# ═══════════════════════════════════════════════════════════

def _advance_not_collectable(advance_id: int, reason_label: str) -> BusinessError:
    return BusinessError(
        code=ErrorCode.PROJECT_ADVANCE_NOT_COLLECTABLE,
        data={"advance_id": advance_id, "reason_label": reason_label},
    )


def _collect_from_advance(db: Any, account_id: int, advance_id: int,
                          declared_amount: Decimal | None) -> tuple[Any, Decimal, int]:
    """个人垫付归集：金额与凭证都取自那张垫付单，归集行不再过第二遍账（#167）。

    可引用的垫付单有三个硬条件：本账本内、未冲红、借方是 4001 生产成本——
    借 1403/1405 的垫付买的是存货，那批货要由「项目领用」出库进 4001，不能直接挂归集行。
    """
    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_id,
        models.PersonalAdvance.account_id == account_id,
    ).first()
    if advance is None:
        raise _advance_not_collectable(advance_id, "本账本查不到该垫付单")
    if advance.is_reversed:
        raise _advance_not_collectable(advance.id, "垫付单已冲红，凭证不再生效")
    if advance.debit_account_code != PRODUCTION_COST:
        raise _advance_not_collectable(
            advance.id,
            f"借方科目是 {advance.debit_account_code}，不是 {PRODUCTION_COST} 生产成本"
            "（存货类垫付请走「项目领用」出库，费用类垫付不要挂归集行）")
    amount = advance.amount.quantize(Q2, rounding=ROUND_HALF_UP)
    if declared_amount is not None and _d(declared_amount).quantize(Q2, rounding=ROUND_HALF_UP) != amount:
        raise BusinessError(
            code=ErrorCode.PROJECT_ADVANCE_AMOUNT_MISMATCH,
            data={"advance_id": advance.id, "amount": _d(declared_amount).quantize(Q2, rounding=ROUND_HALF_UP),
                  "advance_amount": amount},
        )

    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        raise _advance_not_collectable(advance.id, "总账真实归属尚未核实")
    vouchers = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.PERSONAL_ADVANCE.value,
        AccountMove.source_id == advance.id,
        AccountMove.is_reversal.is_(False), AccountMove.state == "posted",
    ).all()
    if len(vouchers) != 1:
        raise _advance_not_collectable(advance.id, "该垫付单缺少唯一正式原凭证，无法引用")
    voucher = vouchers[0]
    if db.query(AccountMove.id).filter_by(ledger_id=ledger_id,reversed_entry_id=voucher.id,
                                         is_reversal=True,state="posted").first() is not None:
        raise _advance_not_collectable(advance.id, "原垫付凭证已冲红，无法引用")
    from models_finance import AccountMoveLine, LedgerAccount
    lines = db.query(AccountMoveLine, LedgerAccount).join(LedgerAccount,
        LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id == voucher.id, LedgerAccount.ledger_id == ledger_id).all()
    production = sum((line.debit_l2 - line.credit_l2 for line, account in lines
                      if account.code == PRODUCTION_COST), Decimal("0"))
    payable = sum((line.credit_l2 - line.debit_l2 for line, account in lines
                   if account.code == OTHER_PAYABLES), Decimal("0"))
    if production != amount or payable != amount:
        raise _advance_not_collectable(advance.id, "原垫付4001/2241实际凭证金额与原单不一致")
    return advance, amount, voucher.id


def _hardware_entry_invalid(field_label: str) -> BusinessError:
    return BusinessError(
        code=ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID,
        data={"field_label": field_label},
    )


def _assert_pending_labor_shape(data) -> None:
    """命令层闸门：用工性质待核只许关联已有垫付单，不能新开付款、不能代扣。

    与 schema 校验器同一套判据的第二道（pydantic 可被直构绕过，先例 #252/#290）：
    待核期间贷方科目与个税处理都未定，任何新过账形态都是先付再猜。
    """
    if data.labor_engagement != LaborEngagement.PENDING:
        return
    if data.personal_advance_id is None:
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE,
            data={"field_label": "缺少 personal_advance_id（待核只许关联已有垫付单，不能新开付款）"},
        )
    if data.channel is not None:
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE,
            data={"field_label": f"channel={data.channel}（待核期间不能新开付款通道）"},
        )
    if _d(data.withholding_tax_amount) > 0:
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE,
            data={"field_label": "withholding_tax_amount（待核期间不代扣个税）"},
        )


def _require_hardware_notes(data) -> None:
    """无票硬件行必须留下说明：完全空白的说明拒绝，写了一半的由系统补齐标准说明。

    这条线的价值全在说明里：没有发票、没有明细，半年后能靠的就只剩这段文字。空白说明等于
    把「待核」这件事从记录里抹掉，所以拒绝并点名要求；而只要调用方写了暂称/暂估/待核中的
    任一部分，说明补全交给 `pending_details_text`，不逼着界面与 AI 逐字抄同一句话。
    """
    if not (data.notes or "").strip():
        raise BusinessError(
            code=ErrorCode.PROJECT_HARDWARE_NOTE_REQUIRED,
            data={"missing_fields": "、".join(missing_pending_details("", data.entry_type))},
        )


def _assert_hardware_entry_shape(data) -> None:
    """命令层闸门：无票硬件只能「关联已有垫付单」，不能自己过账（pydantic 可被直构绕过）。

    与 schema 校验器同一套判据的第二道：命令对象可以直接 new 出来，双计的承重位在下方的
    过账分支，所以闸门必须落在分支这边。判据只有一处措辞表，两处都调它。
    """
    if not needs_pending_details(data.entry_type):
        return
    if data.personal_advance_id is None:
        raise _hardware_entry_invalid("缺少 personal_advance_id（必须选已有垫付单）")
    if data.channel is not None:
        raise _hardware_entry_invalid(f"channel={data.channel}（该入口不能自己过账）")
    if data.partner_id is not None or data.partner_type is not None:
        raise _hardware_entry_invalid("partner_id/partner_type（不得虚构供应商）")
    if _d(data.withholding_tax_amount) > 0:
        raise _hardware_entry_invalid("withholding_tax_amount（无票硬件没有代扣个税）")
    if data.labor_engagement is not None:
        raise _hardware_entry_invalid("labor_engagement（无票硬件不是人工）")


def _is_unpaid_outsource(data: ProjectCostEntryCreate) -> bool:
    return (data.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES
            and data.channel == ProjectCostChannel.PAYABLE
            and data.personal_advance_id is None)


def _verify_unpaid_outsource_replay(db: Any, account_id: int,
                                   data: ProjectCostEntryCreate, entry) -> bool:
    """仅校验未付外包的同键重放；其它成本入口的原重放约定不变。"""
    from finance_integration import get_existing_ledger_id

    proposed = _is_unpaid_outsource(data)
    move = None
    lines = None
    if entry.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES:
        ledger_id = get_existing_ledger_id(db, account_id)
        move = db.query(AccountMove).filter(
            AccountMove.id == entry.voucher_ref, AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.PROJECT_COST_ENTRY.value,
            AccountMove.source_id == entry.id, AccountMove.state == "posted",
        ).first()
        if move is not None:
            entries = db.query(
                models.LedgerAccount.code, models.AccountMoveLine).join(
                models.LedgerAccount, models.AccountMoveLine.ledger_account_id == models.LedgerAccount.id,
            ).filter(models.AccountMoveLine.move_id == move.id,
                     models.LedgerAccount.ledger_id == ledger_id).all()
            lines = dict(entries)
            if len(entries) != 2:
                lines.pop(PRODUCTION_COST, None)
    if not proposed and not (lines and ACCOUNTS_PAYABLE in lines):
        return False

    if (proposed and lines and set(lines) == {PRODUCTION_COST, ACCOUNTS_PAYABLE}
            and entry.project_id == data.project_id and entry.amount_l1 == data.amount
            and (entry.source_type, entry.source_id) == (data.source_type, data.source_id)
            and (entry.notes or "") == pending_details_text(data.notes, data.entry_type)
            and move.date_l1 == data.entry_date and data.withholding_tax_amount == 0):
        cost, payable = lines[PRODUCTION_COST], lines[ACCOUNTS_PAYABLE]
        if (cost.debit_l2 == payable.credit_l2 == entry.amount_l1
                and cost.credit_l2 == payable.debit_l2 == 0
                and payable.partner_id == data.partner_id
                and payable.partner_type == (data.partner_type if data.partner_id is not None else None)):
            return True

    name = db.query(models.Project.name).filter(
        models.Project.id == entry.project_id, models.Project.account_id == account_id,
    ).scalar()
    label = f"「{name}」" if name else f"项目 #{entry.project_id}"
    raise BusinessError(
        code=ErrorCode.DUPLICATE_ENTRY,
        data={"project_id": entry.project_id, "entry_id": entry.id,
              "details": f"已有{label}成本记录 #{entry.id}，未能匹配本次外包。"
                         "本次未更正，也未新增成本或应付款。"},
        ai_instruction=("STOP_RETRYING. 请先核对同账本原项目、外包应付款和凭证；"
                        "同一笔改口不要换键另记。"),
    )


def existing_unpaid_outsource(db: Any, account_id: int, data: ProjectCostEntryCreate) -> dict | None:
    """只读：查明确匹配的原外包凭证；改口须停下核对。"""
    entry = _find_idempotent_entry(db, account_id, _normalize_idempotency_key(data.idempotency_key))
    if entry is not None and _verify_unpaid_outsource_replay(db, account_id, data, entry):
        return {"entry_id": entry.id, "project_id": entry.project_id, "voucher_ref": entry.voucher_ref,
                "amount": entry.amount_l1}
    return None


@dataclass
class CreateProjectCostEntry(Command):
    data: ProjectCostEntryCreate = None

    # 归集/挂账的业务日期；期间已月结由派发闸门统一拦
    business_date_field = "data.entry_date"

    contract = CommandContract(
        impact=PROJECT_COST_IMPACT,
        validation_waiver=(
            "归集校验（项目在办、渠道与付款通道一致、代扣个税只在人工、无票硬件只关联"
            "已有垫付、防双重结转的来源检查）依赖 handler 已加载的项目与来源单据，"
            "且在写库前一次完成。"),
        idempotency=IdempotencyDecl(
            key="data.idempotency_key",
            source="归集输入契约的 idempotency_key：同账本同键命中已有归集行即重放"),
        audit_waiver=(
            "本批只立契约与幂等；归集的 log_op 仍在 handler 内，"
            "文案迁移随审计一族另批进行。"),
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：重试已成功的归集返回首次结果。"""
        data = self.data
        if data is None:
            return None
        key = _normalize_idempotency_key(getattr(data, 'idempotency_key', None))
        if not key:
            return None
        project = db.query(models.Project).filter(
            models.Project.id == data.project_id,
            models.Project.account_id == self.account_id,
        ).first()
        if project is None:
            return None
        existing = _find_idempotent_entry(db, self.account_id, key)
        if existing is not None:
            _verify_unpaid_outsource_replay(db, self.account_id, data, existing)
            return _replay_idempotent_result(db, existing, project)
        return None


def prepare_project_cost(cmd, db):
    data = cmd.data
    if data.channel == ProjectCostChannel.CASH:
        from services.manual_cash_policy import require_manual_cash_writes_enabled
        require_manual_cash_writes_enabled()
    project = _get_project(db, cmd.account_id, data.project_id)

    if data.entry_type == ProjectCostEntryType.ISSUE_MATERIALS:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "硬件领用必须走项目领用出库，不能直接挂归集行"},
        )

    # 无票硬件（#290）：只建立「项目 ↔ 已有垫付单」关联，凭证沿用那张垫付单；
    # 说明必须在写库前核到要点，缺项拒绝而不是替用户补默认说明。
    _assert_hardware_entry_shape(data)
    if needs_pending_details(data.entry_type):
        _require_hardware_notes(data)
    _assert_pending_labor_shape(data)

    idempotency_key = _normalize_idempotency_key(data.idempotency_key)
    advance = None
    credit_code = None
    referenced_voucher_id = None
    if data.personal_advance_id is not None:
        advance, amount, referenced_voucher_id = _collect_from_advance(
            db, cmd.account_id, data.personal_advance_id,
            _d(data.amount).quantize(Q2, rounding=ROUND_HALF_UP) if data.amount is not None else None,
        )
    else:
        credit_code = PROJECT_COST_CHANNEL_CREDIT_ACCOUNTS[data.channel]
        if data.channel == ProjectCostChannel.BANK and data.bank_account_id is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "银行现结通道必须提供 bank_account_id"},
            )
        if data.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES \
                and data.channel == ProjectCostChannel.PAYROLL:
            raise BusinessError(
                code=ErrorCode.PROJECT_COST_CHANNEL_INVALID,
                data={"credit_account_code": data.channel,
                      "valid_values_text": legal_values_text(PROJECT_COST_CHANNEL_VALUES)},
            )
        amount = _d(data.amount).quantize(Q2, rounding=ROUND_HALF_UP)

    labor_engagement = data.labor_engagement
    channel_label = data.channel or "个人垫付单"
    if data.entry_type == ProjectCostEntryType.LABOR:
        if labor_engagement is None:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_ENGAGEMENT_INVALID,
                data={"labor_engagement": None, "credit_account_code": channel_label,
                      "valid_values_text": legal_values_text(LABOR_ENGAGEMENT_VALUES)},
            )
        is_payroll = data.channel == ProjectCostChannel.PAYROLL
        if (labor_engagement == LaborEngagement.LONG_TERM) != is_payroll:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_ENGAGEMENT_INVALID,
                data={"labor_engagement": labor_engagement,
                      "credit_account_code": channel_label,
                      "valid_values_text": legal_values_text(LABOR_ENGAGEMENT_VALUES)},
            )
    else:
        labor_engagement = None

    withholding = _d(data.withholding_tax_amount).quantize(Q2, rounding=ROUND_HALF_UP)
    if withholding >= amount or (
            data.channel == ProjectCostChannel.PAYROLL and withholding > 0):
        raise BusinessError(
            code=ErrorCode.PROJECT_LABOR_WITHHOLDING_INVALID,
            data={"withholding_tax_amount": withholding, "amount": amount},
        )

    if data.partner_id is not None and not data.partner_type:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "提供 partner_id 时必须同时提供 partner_type"},
        )

    source_type = data.source_type
    source_id = data.source_id
    if advance is not None:
        voucher = db.get(AccountMove, referenced_voucher_id)
        if voucher.date_l1 != data.entry_date:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":
                "沿用垫付凭证的归集日期必须是原凭证业务日期，不能移动到其他期间。"})
        source_type = EntityType.PERSONAL_ADVANCE.value
        source_id = advance.id

    # 命令层第二道闸门（#252）：pydantic 校验器只在构造入参模型时触发，直接构命令
    # 对象就能绕过去，而双计的承重位是下面 `if advance is None: post_journal` 这条
    # 过账分支——闸门必须落在分支这边。取值只用 enums 那一张表，两处不抄第二份。
    if advance is None and source_type in PROJECT_COST_SELF_POSTED_SOURCES:
        raise BusinessError(
            code=ErrorCode.PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY,
            data={"source_type": source_type,
                  "entry_hint": PROJECT_COST_SELF_POSTED_SOURCES[source_type]},
        )

    if source_type is not None:
        if source_type in PROJECT_COST_FORBIDDEN_SOURCE_TYPES:
            raise BusinessError(
                code=ErrorCode.PROJECT_COST_SOURCE_FORBIDDEN,
                data={"source_label": _source_label(source_type, source_id)},
            )
        existing = db.query(models.ProjectCostEntry).filter(
            models.ProjectCostEntry.account_id == cmd.account_id,
            models.ProjectCostEntry.source_type == source_type,
            models.ProjectCostEntry.source_id == source_id,
        ).first()
        if existing is not None:
            raise BusinessError(
                code=ErrorCode.PROJECT_COST_SOURCE_COLLECTED,
                data={
                    "source_label": _source_label(source_type, source_id),
                    "project_name": project.name,
                    "entry_id": existing.id,
                },
            )

    return dict(project=project,advance=advance,amount=amount,credit_code=credit_code,
        referenced_voucher_id=referenced_voucher_id,labor_engagement=labor_engagement,
        withholding=withholding,source_type=source_type,source_id=source_id,
        idempotency_key=idempotency_key)


def project_cost_journal_source(data, amount, credit_code, withholding, entry_id=None):
    return {"amount":amount,"credit_account_code":credit_code,"withholding_tax_amount":withholding,
        "date":data.entry_date.isoformat(),"partner_id":data.partner_id,"partner_type":data.partner_type,
        "source_model":EntityType.PROJECT_COST_ENTRY.value,"source_id":entry_id}


def project_bank_actual_amount(db, source):
    from engine_journal import JournalEngine
    from account_codes import BANK_DEPOSITS
    lines, _, _ = JournalEngine(db)._build(EntityType.PROJECT_COST_ENTRY, source)
    bank = [line["credit"] - line["debit"] for line in lines if line["account_code"] == BANK_DEPOSITS]
    if len(bank) != 1 or bank[0] <= 0:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"项目银行实付无法从唯一原凭证通道核明"})
    return bank[0]


@register(CreateProjectCostEntry)
class CreateProjectCostEntryHandler(CommandHandler):
    @reads(PersonalAdvance.amount_l1)
    @reads(PersonalAdvance.amount_l2)
    @writes(ProjectCostEntry.amount_l1)
    def handle(self, cmd: CreateProjectCostEntry, db: Any) -> Any:
        data = cmd.data
        replay = cmd.replay_if_already_applied(db)
        if replay is not None:
            return replay
        prepared = prepare_project_cost(cmd, db)
        project, advance, amount = prepared["project"], prepared["advance"], prepared["amount"]
        credit_code, referenced_voucher_id = prepared["credit_code"], prepared["referenced_voucher_id"]
        labor_engagement, withholding = prepared["labor_engagement"], prepared["withholding"]
        source_type, source_id = prepared["source_type"], prepared["source_id"]
        idempotency_key = prepared["idempotency_key"]
        entry = models.ProjectCostEntry(
            account_id=cmd.account_id,
            project_id=project.id,
            entry_type=data.entry_type,
            amount_l1=amount,
            source_type=source_type,
            source_id=source_id,
            voucher_ref=referenced_voucher_id,
            idempotency_key=idempotency_key,
            notes=pending_details_text(data.notes, data.entry_type),
        )
        db.add(entry)
        db.flush()

        if data.entry_type == ProjectCostEntryType.LABOR:
            record_fact(
                db, cmd.account_id, cmd.operator,
                subject_type=EntityType.PROJECT_COST_ENTRY.value,
                subject_id=entry.id,
                fact_kind="labor_engagement",
                value=labor_engagement,
                source_type=data.labor_evidence_source,
                source_detail=data.labor_evidence_detail,
                confirmed=labor_engagement != LaborEngagement.PENDING,
            )

        if data.channel == ProjectCostChannel.BANK:
            BankEngine(db, cmd.account_id).record_transaction(
                bank_account_id=data.bank_account_id,
                transaction_type="outflow",
                amount=project_bank_actual_amount(db, project_cost_journal_source(data, amount, credit_code, withholding, entry.id)),
                transaction_date=datetime.combine(data.entry_date, time.min),
                description=f"项目成本归集: {project.name} {data.entry_type}",
                # 项目归集付款（外包/人工/领用摊回）按业务事实归经营收付（#216）
                business_kind=FlowBusinessKind.PROJECT_COST,
                source_type=EntityType.PROJECT_COST_ENTRY.value,
                source_id=entry.id,
            )

        if advance is None:
            voucher = post_journal(db, cmd.account_id, EntityType.PROJECT_COST_ENTRY,
                project_cost_journal_source(data, amount, credit_code, withholding, entry.id))
            entry.voucher_ref = voucher.id

        if advance is None:
            credit_text = f"贷方 {credit_code}"
            hint_text = (f"已计入 {PRODUCTION_COST} 生产成本 {amount}，贷方 {credit_code}；"
                         "一次性劳务与长期雇佣的判定依据已随业务事实记录保存。")
            if _is_unpaid_outsource(data):
                hint_text = f"已记外包成本 {amount}（借 4001、贷 2202），尚未付款。"
        else:
            credit_text = (f"沿用个人垫付单 {advance.advance_no} 的凭证 #{entry.voucher_ref}，"
                           f"未重复过账")
            hint_text = (
                f"已计入 {PRODUCTION_COST} 生产成本 {amount}，凭证沿用个人垫付单 "
                f"{advance.advance_no}：这笔支出的 {OTHER_PAYABLES} 其他应付款仍挂在垫付单上，"
                f"偿还原垫付单走 repay_personal_advance（垫付单 #{advance.id}），"
                "不要为同一笔支出另挂归集行或再过一遍账。"
            )
            if labor_engagement == LaborEngagement.PENDING:
                hint_text = (
                    f"已关联个人垫付单 {advance.advance_no}（金额 {amount}，凭证沿用 "
                    f"#{entry.voucher_ref}，未重复过账）；用工性质待核：本行确认前禁止结转，"
                    f"确认后走 confirm_project_labor（归集行 #{entry.id}）"
                    "填写正式用工性质与判定依据。"
                )
            if needs_pending_details(data.entry_type):
                hint_text = (
                    f"已在项目「{project.name}」建立与垫付单 {advance.advance_no} 的关联，"
                    f"金额 {amount} 与凭证 #{entry.voucher_ref} 都取自那张垫付单：未新增付款、"
                    f"未新增应付款、未生成第二张生产成本凭证，公司银行余额不变。"
                    f"这条是明细及票据待核的无票硬件（暂称口径，不代表已核实台数）："
                    f"要结转请走 transfer_project_cost 并传 entry_ids=[{entry.id}] 单独结这一行；"
                    f"取得明细或发票后把资料关联回垫付单 {advance.advance_no} 与本归集行，"
                    "金额、日期或税务处理要更正时走红冲 + 重录，原凭证与审计记录保留。"
                )

        log_op(
            db, cmd.account_id, "create", EntityType.PROJECT_COST_ENTRY.value, entry.id,
            f"项目归集（{data.entry_type}）：项目「{project.name}」金额 {amount}，{credit_text}"
            + (f"，代扣个税 {withholding}" if withholding > 0 else "")
            + (f"；{PENDING_DETAILS_CAVEAT}" if needs_pending_details(data.entry_type) else ""),
            operator=cmd.operator,
        )

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PROJECT_COST_ENTRY,
            entity_id=entry.id,
            summary=(
                f"项目「{project.name}」归集 {data.entry_type} {amount} 成功（{credit_text}）"
                + (f"，代扣个税 {withholding}" if withholding > 0 else "")
            ),
            ai_hint=hint_text,
            data={
                "entry_id": entry.id,
                "project_id": project.id,
                "entry_type": data.entry_type,
                "amount": amount,
                "credit_account_code": credit_code,
                "personal_advance_id": advance.id if advance is not None else None,
                "personal_advance_no": advance.advance_no if advance is not None else None,
                "withholding_tax_amount": withholding,
                "labor_engagement": labor_engagement,
                "voucher_ref": entry.voucher_ref,
                "pending_details": needs_pending_details(data.entry_type),
            },
            changes={
                "production_cost": {"amount": f"+{amount}"},
                "credit_account_code": credit_code,
                "voucher_ref": entry.voucher_ref,
            } if advance is None else {
                "production_cost": {"amount": f"+{amount}"},
                "voucher_ref": entry.voucher_ref,
                "personal_advance_no": advance.advance_no,
                "note": "沿用垫付单凭证，未新增凭证，其他应付款余额不变",
            },success=True).to_dict()


@dataclass(kw_only=True)
class ConfirmProjectLaborEngagement(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """确认待核人工行的最终用工性质：只写业务事实与解锁结转，不改任何凭证。

    重分类或税务处理不在本命令范围，另走正式通道；已确认性质的改判走业务事实更正入口。
    """
    entry_id: int
    data: ProjectLaborConfirm
    contract = CommandContract(
        impact=PROJECT_LABOR_IMPACT,
        validation=(ValidationCheck("pending_labor_evidence", actual_labor),),
        audit=lambda cmd, db, result: () if result["data"].get("idempotent_replay") else (
            AuditRecord(operation="update", entity_type=EntityType.PROJECT_COST_ENTRY.value,
                entity_id=cmd.entry_id, detail=(f"用工性质确认：{LaborEngagement.PENDING} → {cmd.data.labor_engagement}；"
                    f"依据（{cmd.data.labor_evidence_source}）：{cmd.data.labor_evidence_detail}")),),
    )


@register(ConfirmProjectLaborEngagement)
class ConfirmProjectLaborEngagementHandler(CommandHandler):
    def handle(self, cmd: ConfirmProjectLaborEngagement, db: Any) -> Any:
        entry, fact = actual_labor(cmd, db)
        current = fact.value
        if current == cmd.data.labor_engagement:
            return OperationResult(
                operation=OperationType.UPDATE,
                entity_type=EntityType.PROJECT_COST_ENTRY,
                entity_id=entry.id,
                summary=f"归集行 #{entry.id} 用工性质已是 {current}（重复确认返回原结果）",
                ai_hint="事实未变，不重复写审计；结转闸按当前事实值放行。",
                data={"entry_id": entry.id, "previous_value": current,
                      "labor_engagement": current, "idempotent_replay": True},
                changes={}, success=True).to_dict()
        record_fact(
            db, cmd.account_id, cmd.operator,
            subject_type=EntityType.PROJECT_COST_ENTRY.value,
            subject_id=entry.id,
            fact_kind="labor_engagement",
            value=cmd.data.labor_engagement,
            source_type=cmd.data.labor_evidence_source,
            source_detail=cmd.data.labor_evidence_detail,
            confirmed=True,
        )
        db.flush()
        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.PROJECT_COST_ENTRY,
            entity_id=entry.id,
            summary=f"归集行 #{entry.id} 用工性质已确认：{cmd.data.labor_engagement}",
            ai_hint="确认只更新业务事实并解锁结转，未改任何凭证；"
                    "结转走 transfer_project_cost，重分类或税务处理另走正式通道。",
            data={"entry_id": entry.id, "previous_value": LaborEngagement.PENDING,
                  "labor_engagement": cmd.data.labor_engagement},
            changes={}, success=True).to_dict()
