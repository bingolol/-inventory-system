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

from enums import TransactionType
from utils.dataclass_compat import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Any, Optional

import models
from account_codes import OTHER_PAYABLES, PRODUCTION_COST
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_batch4_master import BATCH4_MASTER_IMPACT
from commands.impact_project_labor import PROJECT_LABOR_IMPACT, actual_labor, same_labor_confirmation
from commands.impact_project_issue import PROJECT_ISSUE_IMPACT
from commands.impact_project_cost import PROJECT_COST_IMPACT
from crud.base import log_op
from domain.idempotency_keys import normalize_key
from domain.project_cost import (
    PENDING_DETAILS_CAVEAT, needs_pending_details,
    pending_details_text,
)
from engine_bank import BankEngine
from engine_inventory import InventoryEngine
from enums import (
    FlowBusinessKind,
    LaborEngagement,
    ProjectCostChannel,
    ProjectCostEntryType,
)
from errors import BusinessError, ErrorCode
from finance_integration import post_journal
from lineage import reads, writes
from operation_result import EntityType, OperationResult, OperationType
from schemas.project import ProjectCostEntryCreate, ProjectCreate, ProjectIssueCreate, ProjectLaborConfirm
from services.business_facts import record_fact
from services.project_reads import (
    _require_project_cost_channel, find_idempotent_entry, get_active_project,
    is_unpaid_outsource, issue_inventory_account_code, matching_project_issue,
    prepare_project_cost, project_bank_actual_amount, project_cost_journal_source,
    verify_unpaid_outsource_replay,
)
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from models import PersonalAdvance, ProjectCostEntry, StockMove

def _require_project_exists(cmd, db: Any) -> None:
    """校验项目存在且属于本账本；不判状态（关闭的项目也要能改回来）。"""
    project = db.query(models.Project.id).filter(
        models.Project.id == cmd.project_id,
        models.Project.account_id == cmd.account_id,
    ).first()
    if project is None:
        raise BusinessError(code=ErrorCode.PROJECT_NOT_FOUND,
                            data={"project_id": cmd.project_id})


def _production_cost_changes(amount: Decimal, credit_code: str, voucher_id: int) -> dict:
    return {
        "production_cost": {"amount": f"+{amount}"},
        "credit_account_code": credit_code,
        "voucher_ref": voucher_id,
    }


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
        project = get_active_project(db, cmd.account_id, data.project_id)

        idempotency_key = normalize_key(data.idempotency_key)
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

        inventory_account_code = issue_inventory_account_code(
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
        _require_project_cost_channel(data)
        key = normalize_key(getattr(data, 'idempotency_key', None))
        if not key:
            return None
        project = db.query(models.Project).filter(
            models.Project.id == data.project_id,
            models.Project.account_id == self.account_id,
        ).first()
        if project is None:
            return None
        existing = find_idempotent_entry(db, self.account_id, key)
        if existing is not None:
            verify_unpaid_outsource_replay(db, self.account_id, data, existing)
            return _replay_idempotent_result(db, existing, project)
        return None


@register(CreateProjectCostEntry)
class CreateProjectCostEntryHandler(CommandHandler):
    @reads(PersonalAdvance.amount_l1)
    @reads(PersonalAdvance.amount_l2)
    @writes(ProjectCostEntry.amount_l1)
    def handle(self, cmd: CreateProjectCostEntry, db: Any) -> Any:
        data = cmd.data
        _require_project_cost_channel(data)
        replay = cmd.replay_if_already_applied(db)
        if replay is not None:
            return replay
        prepared = prepare_project_cost(db, cmd.account_id, data)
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
                transaction_type=TransactionType.OUTFLOW,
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
            if is_unpaid_outsource(data):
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
                entity_id=cmd.entry_id, detail=(f"用工性质确认：{result['data']['previous_value']} → {cmd.data.labor_engagement}；"
                    f"依据（{cmd.data.labor_evidence_source}）：{cmd.data.labor_evidence_detail}")),),
    )


@register(ConfirmProjectLaborEngagement)
class ConfirmProjectLaborEngagementHandler(CommandHandler):
    def handle(self, cmd: ConfirmProjectLaborEngagement, db: Any) -> Any:
        entry, fact = actual_labor(cmd, db)
        current = fact.value
        if same_labor_confirmation(fact, cmd.data):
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
            data={"entry_id": entry.id, "previous_value": current,
                  "labor_engagement": cmd.data.labor_engagement},
            changes={}, success=True).to_dict()
