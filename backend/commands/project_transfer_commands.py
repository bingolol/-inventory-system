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

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

import models
from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
from commands.base import Command, CommandHandler, register
from commands.contract import CommandContract, IdempotencyDecl
from commands.impact_project_transfer import PROJECT_TRANSFER_IMPACT, validate_entry_sources
from crud.base import log_op
from domain.project_cost import needs_pending_details, with_pending_details_caveat
from enums import LaborEngagement, ProjectCostEntryType, ProjectCostTransferStatus
from errors import BusinessError, ErrorCode
from finance_integration import post_journal, reverse_journal
from lineage import reads, writes
from operation_result import EntityType, OperationResult, OperationType
from schemas.project import ProjectCostTransferCreate, ProjectCostTransferReverse
from services.business_facts import recorded_value
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from models import ProjectCostEntry, ProjectCostTransfer, ProjectCostTransferItem


# ═══════════════════════════════════════════════════════════
# 共用判据：哪些归集行"已结转"（月结 #168 / 台账 #167 复用）
# ═══════════════════════════════════════════════════════════

def posted_entry_transfer_ids(db: Any, account_id: int) -> dict[int, int]:
    """归集行 ID → 当前有效结转它的批次 ID（台账逐行标注“结转到哪一批”）。

    与 `consumed_entry_ids` 同一判据、同一次查询：只有 status=posted 的批次算已结转，
    红冲批次不在此列，对应归集行仍显示未结转。
    """
    rows = (
        db.query(models.ProjectCostTransferItem.project_cost_entry_id,
                 models.ProjectCostTransferItem.transfer_id)
        .join(models.ProjectCostTransfer,
              models.ProjectCostTransferItem.transfer_id == models.ProjectCostTransfer.id)
        .filter(
            models.ProjectCostTransferItem.account_id == account_id,
            models.ProjectCostTransfer.status == ProjectCostTransferStatus.POSTED,
        ).all()
    )
    return {row[0]: row[1] for row in rows}


def consumed_entry_ids(db: Any, account_id: int) -> set[int]:
    """被有效（status=posted）结转批次关联的归集行 ID 集合。"""
    return set(posted_entry_transfer_ids(db, account_id))


def get_unclosed_project_entries(db: Any, account_id: int, project_id: int) -> list:
    """该项目尚未被有效结转批次消费的归集行（结转命令与月结行级过滤共用同一判据）。"""
    consumed = consumed_entry_ids(db, account_id)
    query = db.query(models.ProjectCostEntry).filter(
        models.ProjectCostEntry.account_id == account_id,
        models.ProjectCostEntry.project_id == project_id,
    )
    if consumed:
        query = query.filter(models.ProjectCostEntry.id.notin_(consumed))
    return query.order_by(models.ProjectCostEntry.id).all()


def _get_transfer_project(db: Any, account_id: int, project_id: int):
    project = db.query(models.Project).filter(
        models.Project.id == project_id,
        models.Project.account_id == account_id,
    ).first()
    if project is None:
        raise BusinessError(code=ErrorCode.PROJECT_NOT_FOUND,
                            data={"project_id": project_id})
    return project


def _entry_amount(entry, project_name: str) -> Decimal:
    """归集行金额是结转真相源；缺值一律拒绝，不用别的金额或推算值顶替（G-40）。"""
    if entry.amount_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "project_cost_entry.amount_l1",
                  "field_label": f"项目「{project_name}」归集行 ID={entry.id} 的归集金额"},
        )
    return _d(entry.amount_l1)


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


def _latest_posted_batch(db: Any, account_id: int, project_id: int):
    return db.query(models.ProjectCostTransfer).filter(
        models.ProjectCostTransfer.account_id == account_id,
        models.ProjectCostTransfer.project_id == project_id,
        models.ProjectCostTransfer.status == ProjectCostTransferStatus.POSTED,
    ).order_by(models.ProjectCostTransfer.id.desc()).first()


def _find_batch_for_entry_ids(db: Any, account_id: int, project_id: int, entry_ids) -> Optional[Any]:
    """存在一个有效批次恰好结转了这批行 → 返回它（按批次勾选重发的幂等命中）。"""
    wanted = set(entry_ids)
    batches = db.query(models.ProjectCostTransfer).filter(
        models.ProjectCostTransfer.account_id == account_id,
        models.ProjectCostTransfer.project_id == project_id,
        models.ProjectCostTransfer.status == ProjectCostTransferStatus.POSTED,
    ).all()
    for batch in batches:
        if {item.project_cost_entry_id for item in batch.items} == wanted:
            return batch
    return None


def _consuming_batch_id(db: Any, account_id: int, entry_id: int) -> Optional[int]:
    """返回当前有效结转某归集行的批次 ID（错误提示用，红冲批次不算）。"""
    row = (
        db.query(models.ProjectCostTransferItem.transfer_id)
        .join(models.ProjectCostTransfer,
              models.ProjectCostTransferItem.transfer_id == models.ProjectCostTransfer.id)
        .filter(
            models.ProjectCostTransferItem.account_id == account_id,
            models.ProjectCostTransferItem.project_cost_entry_id == entry_id,
            models.ProjectCostTransfer.status == ProjectCostTransferStatus.POSTED,
        ).first()
    )
    return row[0] if row else None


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


@dataclass(frozen=True)
class _TransferSelection:
    project: Any
    entries: list
    amount: Decimal
    existing: Optional[ProjectCostTransfer] = None


def _check_payable_service_dates(db: Any, account_id: int, entries: list, transfer_date) -> None:
    """只识别本归集行直接过账、贷应付账款的外包/人工。垫付等其他来源不在此推断。"""
    from account_codes import ACCOUNTS_PAYABLE
    from finance_integration import get_existing_ledger_id

    services = {(e.voucher_ref, e.id) for e in entries
                if e.entry_type in (ProjectCostEntryType.OUTSOURCE_SERVICES, ProjectCostEntryType.LABOR)
                and e.voucher_ref is not None}
    if not services:
        return
    ledger_id = get_existing_ledger_id(db, account_id)
    move, line, acct = models.AccountMove, models.AccountMoveLine, models.LedgerAccount
    rows = db.query(move.id, move.source_id, move.date_l1).join(
        line, line.move_id == move.id).join(acct, acct.id == line.ledger_account_id).filter(
        move.id.in_([ref for ref, _ in services]), move.ledger_id == ledger_id,
        move.source_type == EntityType.PROJECT_COST_ENTRY.value, move.state == "posted",
        acct.ledger_id == ledger_id, acct.code == ACCOUNTS_PAYABLE, line.credit_l2 > 0,
        move.date_l1 > transfer_date,
    ).order_by(move.date_l1.desc(), move.source_id).all()
    for voucher, row_id, when in rows:
        if (voucher, row_id) in services:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"应付成本 #{row_id} 在 {when} 入账，晚于结转日 {transfer_date}。"
                                 "本次未结转，请核对完工日，或只勾选当时已发生的成本。",
                      "transfer_date": transfer_date.isoformat(), "later_entry_id": row_id,
                      "later_date": when.isoformat()},
                ai_instruction="STOP_RETRYING. 不得自动延后结转或擅自拆单。确认要结转的实际批次和日期后再预演。",
            )


def _check_material_dates(db: Any, account_id: int, entries: list, transfer_date) -> None:
    """领料按已过账领料凭证认定业务日。整项或勾选含未来领料时，拒绝整批而非悄悄删行。

    领料凭证的 `source_id` 指向 StockMove（出库流水），不是归集行；归集行只在
    `voucher_ref` 上挂着那张凭证。所以这里按 `voucher_ref` 逐行取日期，不能像
    外包/人工那样用 `(move.id, move.source_id)` 当键——那个键的两位都对不上。
    """
    from finance_integration import get_existing_ledger_id

    issues = [e for e in entries if e.entry_type == ProjectCostEntryType.ISSUE_MATERIALS]
    if not issues:
        return
    vouchers = {entry.voucher_ref for entry in issues if entry.voucher_ref is not None}
    if not vouchers:
        # 一条领料都没挂凭证：与「凭证查不到」同义，不能让它们静默通过。
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"无法核对归集行 #{issues[0].id} 的领料凭证日期，请先核对项目台账。"},
        )
    move = models.AccountMove
    dates = {row_id: when for row_id, when in db.query(move.id, move.date_l1).filter(
        move.ledger_id == get_existing_ledger_id(db, account_id),
        move.id.in_(vouchers),
        move.source_type == EntityType.PROJECT_ISSUE.value,
        move.state == "posted",
    ).all()}
    dated = []
    for entry in issues:
        issue_date = dates.get(entry.voucher_ref)
        if issue_date is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"无法核对归集行 #{entry.id} 的领料凭证日期，请先核对项目台账。"},
            )
        dated.append((issue_date, entry.id))

    latest, row_id = max(dated)
    if latest > transfer_date:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"领料 #{row_id} 在 {latest}，晚于结转日 {transfer_date}。"
                             "本次未结转，请核对完工日，或只勾选当时已发生的成本。",
                  "transfer_date": transfer_date.isoformat(), "later_entry_id": row_id,
                  "later_date": latest.isoformat(),
                  "issued_by_date": sorted(i for day, i in dated if day <= transfer_date)},
            ai_instruction="STOP_RETRYING. 不得自动延后结转或擅自拆单。确认要结转的实际批次和日期后再预演。",
        )


@register(TransferProjectCost)
class TransferProjectCostHandler(CommandHandler):
    @staticmethod
    @reads(ProjectCostEntry.amount_l1)
    def select(cmd: TransferProjectCost, db: Any) -> _TransferSelection:
        data = cmd.data
        project = _get_transfer_project(db, cmd.account_id, data.project_id)

        # ── 选行：整项目全部未结转 / 按批次勾选 ──
        if data.entry_ids is None:
            entries = get_unclosed_project_entries(db, cmd.account_id, project.id)
            if not entries:
                # 重复结转命中首次批次，幂等返回原凭证（不二次过账、不二次写明细）
                replay = _latest_posted_batch(db, cmd.account_id, project.id)
                if replay is not None:
                    return _TransferSelection(project, [], replay.amount_l1, replay)
                raise BusinessError(
                    code=ErrorCode.PROJECT_TRANSFER_NOTHING_TO_TRANSFER,
                    data={"project_name": project.name},
                )
        else:
            entries = db.query(models.ProjectCostEntry).filter(
                models.ProjectCostEntry.account_id == cmd.account_id,
                models.ProjectCostEntry.project_id == project.id,
                models.ProjectCostEntry.id.in_(data.entry_ids),
            ).all()
            found = {e.id for e in entries}
            for entry_id in data.entry_ids:
                if entry_id not in found:
                    raise BusinessError(
                        code=ErrorCode.PROJECT_TRANSFER_ENTRY_INVALID,
                        data={"entry_id": entry_id, "project_name": project.name},
                    )
            # 同批重复提交命中已存在的等价批次 → 幂等返回
            exact = _find_batch_for_entry_ids(db, cmd.account_id, project.id, data.entry_ids)
            if exact is not None:
                return _TransferSelection(project, [], exact.amount_l1, exact)
            consumed = consumed_entry_ids(db, cmd.account_id)
            closed = [e.id for e in entries if e.id in consumed]
            if closed:
                raise BusinessError(
                    code=ErrorCode.PROJECT_TRANSFER_ENTRY_ALREADY_CLOSED,
                    data={"entry_id": closed[0],
                          "transfer_id": _consuming_batch_id(db, cmd.account_id, closed[0])},
                )

        # 用工性质待核的人工行禁结转：性质未定不进主营业务成本，确认后才放行。
        # 事实值读 business_facts 唯一入口，不在这里另写查询口径。
        pending_ids = [
            entry.id for entry in entries
            if entry.entry_type == ProjectCostEntryType.LABOR
            and recorded_value(db, cmd.account_id, EntityType.PROJECT_COST_ENTRY.value,
                               entry.id, "labor_engagement") == LaborEngagement.PENDING
        ]
        if pending_ids:
            raise BusinessError(
                code=ErrorCode.PROJECT_LABOR_ENGAGEMENT_PENDING,
                data={"project_name": project.name,
                      "entry_ids": "、".join(f"#{entry_id}" for entry_id in pending_ids)},
            )

        # ── 台账勾稽（写库前逐分核对，不事后对账）──
        ledger_amount = sum((_entry_amount(e, project.name) for e in entries),
                            Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
        if data.expected_amount is not None and _d(data.expected_amount).quantize(Q2, rounding=ROUND_HALF_UP) != ledger_amount:
            raise BusinessError(
                code=ErrorCode.PROJECT_TRANSFER_LEDGER_MISMATCH,
                data={"transfer_amount": _d(data.expected_amount).quantize(Q2, rounding=ROUND_HALF_UP),
                      "ledger_amount": ledger_amount},
            )

        _check_material_dates(db, cmd.account_id, entries, data.transfer_date)
        _check_payable_service_dates(db, cmd.account_id, entries, data.transfer_date)
        validate_entry_sources(db, cmd.account_id, entries, data.transfer_date)
        return _TransferSelection(project, entries, ledger_amount)

    @reads(ProjectCostEntry.amount_l1)
    @writes(ProjectCostTransferItem.amount_l1)
    # 批次金额与明细行逐分勾稽（明细与批次不同源即拒），结转行金额按归集行落列
    @reads(ProjectCostTransferItem.amount_l1)
    @writes(ProjectCostTransfer.amount_l1)
    def handle(self, cmd: TransferProjectCost, db: Any) -> Any:
        data = cmd.data
        selection = self.select(cmd, db)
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
    selection = TransferProjectCostHandler.select(cmd, db)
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
