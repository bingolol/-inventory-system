"""项目完工结转命令（#166 / ADR-0007 主链路时点 3）。

- 结转凭证：借 6401 主营业务成本 / 贷 4001 生产成本，金额 = 本批次关联的未结转归集行合计。
- 「归集行已结转」用新增两表表达（结转批次表 ProjectCostTransfer + 明细表
  ProjectCostTransferItem），不给 ProjectCostEntry 加 transferred_* 字段（bigboss 拍板）。
- 幂等：复用 post_journal 的 source_model=project_transfer + source_id=批次 ID；
  整项目/同批次重复结转命中"无未结转行"时返回首次批次，不二次过账、不二次写明细。
- 冲红对称：红冲批次 → status=reversed，原结转凭证与明细行都不删（已过账凭证只能
  INSERT 新凭证更正，BR-8），审计轨迹靠新凭证 + log_op 保留；红冲后归集行重新未结转，
  可再次结转。
- 台账勾稽：结转金额在写库前逐分等于本批次关联归集行金额之和，不一致拒绝（不事后对账）。

查询函数 `get_unclosed_project_entries` / `consumed_entry_ids` /
`posted_entry_transfer_ids` 是月结行级过滤（#168）与 #167 台账的共用判据，
别处不复制这套"已结转/未结转"逻辑。
"""

from __future__ import annotations
from services.project_transfer_facts import (
    get_unclosed_project_entries,
    _latest_posted_batch, _find_batch_for_entry_ids, _entry_amount, select_project_transfer,
)

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

import models
from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
from commands.base import Command, CommandHandler, register
from commands.contract import CommandContract, IdempotencyDecl
from commands.impact_project_transfer import PROJECT_TRANSFER_IMPACT
from crud.base import log_op
from domain.project_cost import needs_pending_details, with_pending_details_caveat
from enums import ProjectCostTransferStatus
from errors import BusinessError, ErrorCode
from finance_integration import post_journal, reverse_journal
from lineage import reads, writes
from operation_result import EntityType, OperationResult, OperationType
from schemas.project import ProjectCostTransferCreate, ProjectCostTransferReverse
from services.project_reads import require_project_transfer_target
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from models import ProjectCostEntry, ProjectCostTransfer, ProjectCostTransferItem


# ═══════════════════════════════════════════════════════════
# 共用判据：哪些归集行"已结转"（月结 #168 / 台账 #167 复用）
# ═══════════════════════════════════════════════════════════











def _transfer_replay_key(data) -> Optional[str]:
    """结转的重复判定键：有 entry_ids 时按项目 + 选中行集合，否则按整项目。

    这个键只在声明单里说明「什么时候算重复结转」；判定本身仍由
    replay_if_already_applied 的查询承担（批次是过账后的真相源）。
    """
    if data is None:
        return None
    if data.entry_ids is None:
        return f"project:{data.project_id}:all-unclosed"
    return f"project:{data.project_id}:entries:" + ",".join(
        str(entry_id) for entry_id in sorted(set(data.entry_ids)))








def _transfer_result(batch, project, *, operation: OperationType = OperationType.CREATE,
                     already: bool = False) -> dict:
    amount = _d(batch.amount_l1)
    verb = "完工结转" if operation is OperationType.CREATE else "红冲结转"
    return OperationResult(
        operation=operation,
        entity_type=EntityType.PROJECT_TRANSFER,
        entity_id=batch.id,
        summary=(
            f"项目「{project.name}」{verb} {amount}（借 {MAIN_BUSINESS_COST} 主营业务成本/"
            f"贷 {PRODUCTION_COST} 生产成本，{batch.entry_count} 行）"
            + ("；重复提交，沿用原结转批次，未二次过账" if already else "")
        ),
        ai_hint=(
            f"已按未结转归集行合计结转（借 {MAIN_BUSINESS_COST} 主营业务成本、"
            f"贷 {PRODUCTION_COST} 生产成本）；利润表“减：营业成本”行随之增加，"
            "生产成本期末借方余额相应减少，未完工项目余额仍留在资产负债表存货类。"
            + (f"；本批次含明细及票据待核的无票硬件行，说明已随批次备注保留：{batch.notes}"
               if operation is OperationType.CREATE and batch.notes
               and any(needs_pending_details(i.cost_entry.entry_type)
                       for i in batch.items if i.cost_entry) else "")
            if operation is OperationType.CREATE else
            "已红冲本次结转：原结转凭证与明细行保留不删（审计轨迹靠新凭证），"
            "该批次关联的归集行重新变为未结转，可再次结转。"
        ),
        data={
            "transfer_id": batch.id,
            "project_id": batch.project_id,
            "amount": amount,
            "entry_count": batch.entry_count,
            "status": batch.status,
            "voucher_ref": batch.voucher_ref,
            "idempotent_replay": already,
        },
        changes={
            "production_cost": {"amount": f"-{amount}" if operation is OperationType.CREATE
                                else f"+{amount}"},
            "main_business_cost": {"amount": f"+{amount}" if operation is OperationType.CREATE
                                   else f"-{amount}"},
            "voucher_ref": batch.voucher_ref,
        },success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 1. TransferProjectCost — 完工结转（时点 3）
# ═══════════════════════════════════════════════════════════

@dataclass
class TransferProjectCost(Command):
    data: ProjectCostTransferCreate = None

    # 结转凭证的业务日期；期间已月结由派发闸门统一拦
    business_date_field = "data.transfer_date"

    contract = CommandContract(
        impact=PROJECT_TRANSFER_IMPACT,
        validation_waiver=(
            "结转校验（项目在办、还有未结转行、选中批次归属本账本项目、批次金额与明细"
            "逐分勾稽）依赖 handler 已加载的归集行与批次，且在写库前一次完成。"),
        idempotency=IdempotencyDecl(
            key=lambda cmd, db: _transfer_replay_key(cmd.data),
            source="给了 entry_ids 就按「项目 + 选中归集行集合」判定重复结转；"
                   "没给 entry_ids 时按「项目已无未结转行且已有过账批次」判定"),
        audit_waiver=(
            "本批只立契约与幂等；结转的 log_op 仍在 handler 内，"
            "文案迁移随审计一族另批进行。"),
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：重复结转命中既有批次时返回原批次，不被月结拦。"""
        data = self.data
        if data is None:
            return None
        project = db.query(models.Project).filter(
            models.Project.id == data.project_id,
            models.Project.account_id == self.account_id,
        ).first()
        if project is None:
            return None
        if data.entry_ids is None:
            # 与 handler 同判据：还有未结转行就不算重复结转，交给闸门与 handler 正常流转
            entries = get_unclosed_project_entries(db, self.account_id, project.id)
            if not entries:
                replay = _latest_posted_batch(db, self.account_id, project.id)
                if replay is not None:
                    return _transfer_result(replay, project, already=True)
            return None
        exact = _find_batch_for_entry_ids(db, self.account_id, project.id, data.entry_ids)
        if exact is not None:
            return _transfer_result(exact, project, already=True)
        return None








@register(TransferProjectCost)
class TransferProjectCostHandler(CommandHandler):

    @reads(ProjectCostEntry.amount_l1)
    @writes(ProjectCostTransferItem.amount_l1)
    # 批次金额与明细行逐分勾稽（明细与批次不同源即拒），结转行金额按归集行落列
    @reads(ProjectCostTransferItem.amount_l1)
    @writes(ProjectCostTransfer.amount_l1)
    def handle(self, cmd: TransferProjectCost, db: Any) -> Any:
        data = cmd.data
        selection = select_project_transfer(cmd, db)
        project = selection.project
        if selection.existing is not None:
            return _transfer_result(selection.existing, project, already=True)
        entries = selection.entries
        ledger_amount = selection.amount

        # ── 落批次 + 明细 ──
        # 批次里只要有无票硬件行，待核说明就跟着批次走：结转后「未结转」状态消失，
        # 说明只留在归集行上时，结转台账与月结提示都看不到它了（#290）。
        batch = models.ProjectCostTransfer(
            account_id=cmd.account_id,
            project_id=project.id,
            amount_l1=ledger_amount,
            entry_count=len(entries),
            status=ProjectCostTransferStatus.POSTED,
            transfer_date=data.transfer_date,
            notes=with_pending_details_caveat(data.notes, [e.entry_type for e in entries]),
        )
        db.add(batch)
        db.flush()

        for entry in entries:
            db.add(models.ProjectCostTransferItem(
                account_id=cmd.account_id,
                transfer_id=batch.id,
                project_cost_entry_id=entry.id,
                amount_l1=_entry_amount(entry, project.name),
            ))
        db.flush()

        # 二次防线：批次金额必须逐分等于本批次明细行金额之和（明细与批次不同源即拒）
        detail_sum = sum((_d(item.amount_l1) for item in batch.items), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
        if detail_sum != _d(batch.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP):
            raise BusinessError(
                code=ErrorCode.PROJECT_TRANSFER_LEDGER_MISMATCH,
                data={"transfer_amount": detail_sum, "ledger_amount": batch.amount_l1},
            )

        # ── 过账：借 6401 / 贷 4001，幂等键 = source_model + 批次 ID ──
        voucher = post_journal(db, cmd.account_id, EntityType.PROJECT_TRANSFER, {
            "amount": ledger_amount,
            "date": data.transfer_date.isoformat(),
            "source_model": EntityType.PROJECT_TRANSFER.value,
            "source_id": batch.id,
        })
        batch.voucher_ref = voucher.id

        log_op(
            db, cmd.account_id, "create", EntityType.PROJECT_TRANSFER.value, batch.id,
            f"项目完工结转：项目「{project.name}」结转 {ledger_amount}，"
            f"借 {MAIN_BUSINESS_COST}/贷 {PRODUCTION_COST}，共 {len(entries)} 行",
            operator=cmd.operator,
        )
        db.flush()

        return _transfer_result(batch, project)


def preview_project_transfer(db: Any, account_id: int, data: ProjectCostTransferCreate) -> dict:
    """同一选行与金额口径；只查询，不创建批次、凭证或账簿。"""
    cmd = TransferProjectCost(account_id=account_id, operator="ai", data=data)
    selection = select_project_transfer(cmd, db)
    batch = selection.existing
    return {
        "amount": selection.amount,
        "entry_count": batch.entry_count if batch is not None else len(selection.entries),
        "transfer_id": batch.id if batch is not None else None,
        "date": (batch.transfer_date if batch is not None else data.transfer_date).isoformat(),
    }


# ═══════════════════════════════════════════════════════════
# 2. ReverseProjectCostTransfer — 红冲一次结转（冲红对称）
# ═══════════════════════════════════════════════════════════

def _reversal_gate_date(cmd, db):
    """结转红冲的闸门日期：显式 reversal_date 优先，缺省沿用原结转批次日期
    （与 reverse_journal 的取日口径一致）。批次不存在返回 None，
    由命令自己的 NOT_FOUND 校验报。"""
    data = cmd.data
    if data is None:
        return None
    if data.reversal_date:
        return data.reversal_date
    batch = db.query(models.ProjectCostTransfer).filter(
        models.ProjectCostTransfer.id == data.transfer_id,
        models.ProjectCostTransfer.account_id == cmd.account_id,
    ).first()
    return batch.transfer_date if batch else None


@dataclass
class ReverseProjectCostTransfer(Command):
    data: ProjectCostTransferReverse = None

    # 红冲凭证是真实写入，业务日期按上取；期间已月结由派发闸门统一拦
    business_date_field = _reversal_gate_date

    contract = CommandContract(
        impact=PROJECT_TRANSFER_IMPACT,
        validation_waiver=(
            "红冲校验（批次存在、未红冲过、凭证可定位）依赖 handler 已加载的批次行，"
            "且在写库前一次完成。"),
        idempotency=IdempotencyDecl(
            key="data.transfer_id",
            source="结转批次 ID：同一批次已红冲时重试返回 already 结果，不二次红冲"),
        audit_waiver=(
            "本批只立契约与幂等；红冲的 log_op 仍在 handler 内，"
            "文案迁移随审计一族另批进行。"),
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：已红冲的结转重试返回 already 结果，不被月结拦。"""
        data = self.data
        if data is None:
            return None
        batch = db.query(models.ProjectCostTransfer).filter(
            models.ProjectCostTransfer.id == data.transfer_id,
            models.ProjectCostTransfer.account_id == self.account_id,
        ).first()
        if batch is not None:
            require_project_transfer_target(batch, data.expected_project_id)
        if batch is not None and batch.status == ProjectCostTransferStatus.REVERSED:
            return _transfer_result(batch, batch.project,
                                    operation=OperationType.UPDATE, already=True)
        return None


@register(ReverseProjectCostTransfer)
class ReverseProjectCostTransferHandler(CommandHandler):
    @reads(ProjectCostTransfer.amount_l1)
    def handle(self, cmd: ReverseProjectCostTransfer, db: Any) -> Any:
        data = cmd.data
        batch = db.query(models.ProjectCostTransfer).filter(
            models.ProjectCostTransfer.id == data.transfer_id,
            models.ProjectCostTransfer.account_id == cmd.account_id,
        ).first()
        if batch is None:
            raise BusinessError(code=ErrorCode.PROJECT_TRANSFER_NOT_FOUND,
                                data={"transfer_id": data.transfer_id})
        require_project_transfer_target(batch, data.expected_project_id)
        project = batch.project

        if batch.status == ProjectCostTransferStatus.REVERSED:
            # 幂等：已红冲不再产生第二张红冲凭证
            return _transfer_result(batch, project, operation=OperationType.UPDATE, already=True)

        # 已月结拦截由派发闸门按声明拦（business_date_field 的 callable
        # 取 reversal_date，缺省沿用原结转日期）；这里只算本函数要用的日期。
        reversal_date = data.reversal_date or batch.transfer_date

        actual_reversal = reverse_journal(
            db, cmd.account_id, EntityType.PROJECT_TRANSFER.value, batch.id,
            reversal_date=data.reversal_date,
        )
        if actual_reversal is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details":"原结转没有真实冲回凭证，本次不得恢复未结转状态"})
        batch.status = ProjectCostTransferStatus.REVERSED

        log_op(
            db, cmd.account_id, "reverse", EntityType.PROJECT_TRANSFER.value, batch.id,
            f"红冲项目完工结转：项目「{project.name}」批次 #{batch.id} 金额 {_d(batch.amount_l1)} "
            f"冲回（借 {PRODUCTION_COST}/贷 {MAIN_BUSINESS_COST}），原结转凭证与明细行保留，"
            f"归集行重新未结转",
            operator=cmd.operator,
        )
        db.flush()

        return _transfer_result(batch, project, operation=OperationType.UPDATE)
