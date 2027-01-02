"""项目结转原件、批次与金额的只读选择。命令、月结和效果契约共用同一规则。"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

import models
from account_codes import PRODUCTION_COST
from domain.ledger_sign import signed_by_side
from enums import AccountMoveState, ProjectCostEntryType, ProjectCostTransferStatus
from errors import BusinessError, ErrorCode
from lineage import reads
from models import ProjectCostEntry, ProjectCostTransfer
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.business_facts import is_confirmed_labor_fact, recorded_fact
from utils import Q2, _d
from utils.price import ROUND_HALF_UP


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


@dataclass(frozen=True)
class ProjectTransferSelection:
    project: Any
    entries: list
    amount: Decimal
    existing: Optional[ProjectCostTransfer] = None


def _check_payable_service_dates(db: Any, account_id: int, entries: list, transfer_date) -> None:
    """只识别本归集行直接过账、贷应付账款的外包/人工。垫付等其他来源不在此推断。"""
    from account_codes import ACCOUNTS_PAYABLE
    from services.finance_reads import existing_ledger_id as get_existing_ledger_id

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
    from services.finance_reads import existing_ledger_id as get_existing_ledger_id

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

def _deny(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})

def validate_entry_sources(db,account_id,entries,transfer_date):
    """Every selected original date and 4001 amount comes from its actual owned source."""
    from services.project_reads import project_vouchers
    vouchers=project_vouchers(db,account_id,entries)
    for entry in entries:
        move=vouchers.get(entry.voucher_ref)
        if move is None or move.state!="posted" or move.is_reversal:
            _deny(f"归集行 #{entry.id} 缺少有效原凭证，不能结转")
        if entry.source_type==EntityType.PERSONAL_ADVANCE.value:
            source_type=EntityType.PERSONAL_ADVANCE.value; source_id=entry.source_id
            advance=db.query(models.PersonalAdvance).filter_by(account_id=account_id,id=source_id,is_reversed=False).first()
            if advance is None:_deny(f"归集行 #{entry.id} 原垫付不存在或已冲红")
        elif entry.entry_type=="issue_materials":
            source_type=EntityType.PROJECT_ISSUE.value;source_id=entry.id
            stock=db.query(models.StockMove).filter_by(account_id=account_id,id=entry.source_id,
                source_type=source_type,source_id=entry.id).first()
            if stock is None or stock.total_cost_l2!=entry.amount_l1:
                _deny(f"归集行 #{entry.id} 缺少实际领用出库来源")
        else:
            source_type=EntityType.PROJECT_COST_ENTRY.value;source_id=entry.id
        if move.source_type!=source_type or move.source_id!=source_id or move.date_l1 is None:
            _deny(f"归集行 #{entry.id} 原凭证同账但并非该笔真实来源")
        if db.query(AccountMove.id).filter_by(ledger_id=move.ledger_id,reversed_entry_id=move.id,
            is_reversal=True,state=AccountMoveState.POSTED).first() is not None:
            _deny(f"归集行 #{entry.id} 原凭证已冲红，不能结转")
        if move.date_l1>transfer_date:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":
                f"归集行 #{entry.id} 在 {move.date_l1}，晚于实际结转日 {transfer_date}，请核对批次"})
        lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,
            LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
            AccountMoveLine.move_id==move.id,LedgerAccount.ledger_id==move.ledger_id,
            LedgerAccount.code==PRODUCTION_COST).all()
        amount=sum((signed_by_side(line.debit_l2, line.credit_l2, "net") for line,_ in lines),Decimal("0"))
        if amount!=entry.amount_l1:
            _deny(f"归集行 #{entry.id} 原凭证4001成本金额与实际归集金额不一致")

@reads(ProjectCostEntry.amount_l1)
def select_project_transfer(cmd, db) -> ProjectTransferSelection:
    data = cmd.data
    project = _get_transfer_project(db, cmd.account_id, data.project_id)

    # ── 选行：整项目全部未结转 / 按批次勾选 ──
    if data.entry_ids is None:
        entries = get_unclosed_project_entries(db, cmd.account_id, project.id)
        if not entries:
            # 重复结转命中首次批次，幂等返回原凭证（不二次过账、不二次写明细）
            replay = _latest_posted_batch(db, cmd.account_id, project.id)
            if replay is not None:
                return ProjectTransferSelection(project, [], replay.amount_l1, replay)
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
            return ProjectTransferSelection(project, [], exact.amount_l1, exact)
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
        and not is_confirmed_labor_fact(recorded_fact(
            db, cmd.account_id, EntityType.PROJECT_COST_ENTRY.value, entry.id, "labor_engagement"))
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
    return ProjectTransferSelection(project, entries, ledger_amount)
