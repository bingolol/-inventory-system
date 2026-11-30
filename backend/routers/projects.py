"""项目主档、领用、成本归集与完工结转入口（#165/#166/#183/#167/#290）。

- GET    /api/projects                    项目列表（status 过滤；每行归集合计/已结转/未结转 + 合计）
- GET    /api/projects/collectable-advances  可关联的硬件垫付单候选（借方 4001、未冲红、未被归集）
- GET    /api/projects/{id}/cost-entries  归集台账：逐行明细（来源单、垫付单号、结转批次、凭证日期）
- GET    /api/projects/{id}/transfers     结转台账：按批次呈现结转了哪些行 + 4001 期末余额拆分
- POST   /api/projects                    创建项目主档（#183；同账套重名明确拒绝）
- POST   /api/projects/issues             硬件领用出库（库存 → 4001）
- POST   /api/projects/cost-entries       外包/人工无票归集行（借 4001 / 贷付款通道或个人垫付单凭证）；
                                          无票硬件（hardware_no_invoice）只关联已有垫付单，不重复过账
- POST   /api/projects/transfers          完工结转（借 6401 / 贷 4001，整项目或按批次勾选）
- POST   /api/projects/transfers/reverse  红冲一次结转（归集行重新未结转，凭证/明细保留）

台账金额一律取归集行/批次自己的真相源列，缺值即拒绝（G-40），不用 0 或别的字段顶替。
「已结转/未结转」判据复用 project_transfer_commands 的共用函数：列表的"已结转"
= 归集合计 − 未结转，不在别处另写第二套定义（单一真相源红线）。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

import models
from account_codes import PRODUCTION_COST
from account_dep import get_account_id, get_operator
from commands.base import dispatch
from commands.project_commands import (
    ConfirmProjectLaborEngagement, CreateProject, CreateProjectCostEntry, CreateProjectIssue,
)
from commands.project_transfer_commands import (
    ReverseProjectCostTransfer, TransferProjectCost, get_unclosed_project_entries,
    posted_entry_transfer_ids,
)
from database import get_db
from domain.ledger_sign import signed_by_side
from domain.project_cost import PENDING_DETAILS_LABEL, needs_pending_details
from services.finance_reads import ensure_ledger_id
from services.period_close_reads import list_subaccount_balances
from enums import PROJECT_STATUS_VALUES
from errors import BusinessError, ErrorCode, legal_values_text
from models_finance import AccountMove, Ledger
from operation_result import EntityType, OperationResult
from routers._commands import dispatch_endpoint
from schemas.project import (
    ProjectCostEntryCreate, ProjectCostTransferCreate, ProjectCostTransferReverse,
    ProjectCreate, ProjectIssueCreate, ProjectLaborConfirm,
)
from source_ref import SourceRef
from utils import Q2, _d
from utils.price import minus, ROUND_HALF_UP

router = APIRouter()
router.add_api_route(
    '', dispatch_endpoint(CreateProject, ProjectCreate), methods=['POST'])
router.add_api_route(
    '/issues', dispatch_endpoint(CreateProjectIssue, ProjectIssueCreate), methods=['POST'])
router.add_api_route(
    '/cost-entries', dispatch_endpoint(CreateProjectCostEntry, ProjectCostEntryCreate),
    methods=['POST'])
router.add_api_route(
    '/transfers', dispatch_endpoint(TransferProjectCost, ProjectCostTransferCreate),
    methods=['POST'])
router.add_api_route(
    '/transfers/reverse',
    dispatch_endpoint(ReverseProjectCostTransfer, ProjectCostTransferReverse),
    methods=['POST'])


@router.post('/cost-entries/{entry_id}/confirm-labor', response_model=OperationResult)
def confirm_project_labor(
    entry_id: int,
    data: ProjectLaborConfirm,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """确认待核人工行的最终用工性质：只写业务事实与解锁结转，不改任何凭证。

    只收正式性质（一次性劳务/长期雇佣）且判定依据必填；同值重复确认返回原结果，
    已确认性质的改判走业务事实更正入口。
    """
    return dispatch(ConfirmProjectLaborEngagement(
        account_id=account_id, operator=operator, entry_id=entry_id, data=data), db)

# 归集行来源单据的中文称谓（台账展示用；类型与标识仍由 SourceRef 成对给出）
_SOURCE_LABELS = {
    EntityType.PROJECT_ISSUE.value: "项目领用出库",
    EntityType.PERSONAL_ADVANCE.value: "个人垫付单",
}

# 凭证归属的中文称谓：同一笔成本是沿用别的单据已过的那张凭证，还是本行另建一张
_VOUCHER_ORIGIN_LABELS = {
    EntityType.PERSONAL_ADVANCE.value: "沿用个人垫付单凭证",
    EntityType.PROJECT_ISSUE.value: "沿用领用出库凭证",
    EntityType.PROJECT_COST_ENTRY.value: "本行新建凭证",
}


def _strict_amount(value, field: str, field_label: str) -> Decimal:
    """台账金额是真相源列；缺值一律拒绝，不用 0 或别的字段顶替（G-40）。"""
    if value is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": field, "field_label": field_label},
        )
    return _d(value)


def _entry_amount_strict(entry, project_name: str) -> Decimal:
    return _strict_amount(
        entry.amount_l1, "project_cost_entry.amount_l1",
        f"项目「{project_name}」归集行 ID={entry.id} 的归集金额")


def _require_project(db: Session, account_id: int, project_id: int) -> models.Project:
    project = db.query(models.Project).filter(
        models.Project.id == project_id,
        models.Project.account_id == account_id,
    ).first()
    if project is None:
        raise BusinessError(code=ErrorCode.PROJECT_NOT_FOUND, data={"project_id": project_id})
    return project


def _project_amounts(db: Session, account_id: int, project) -> tuple[Decimal, Decimal, Decimal]:
    """(归集合计, 已结转, 未结转)：未结转取结转命令层判据，已结转 = 合计 − 未结转。"""
    unclosed = get_unclosed_project_entries(db, account_id, project.id)
    unclosed_amount = sum((_entry_amount_strict(e, project.name) for e in unclosed),
                          Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    all_entries = db.query(models.ProjectCostEntry).filter(
        models.ProjectCostEntry.account_id == account_id,
        models.ProjectCostEntry.project_id == project.id,
    ).order_by(models.ProjectCostEntry.id).all()
    collected_total = sum((_entry_amount_strict(e, project.name) for e in all_entries),
                          Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    return collected_total, minus(collected_total, unclosed_amount), unclosed_amount


def _project_entries(db: Session, account_id: int, project_id: int) -> list:
    return db.query(models.ProjectCostEntry).filter(
        models.ProjectCostEntry.account_id == account_id,
        models.ProjectCostEntry.project_id == project_id,
    ).order_by(models.ProjectCostEntry.id).all()


def _advance_nos(db: Session, account_id: int, entries) -> dict[int, str]:
    """归集行引用的垫付单号：台账要能一眼看出这笔成本对应哪张垫付单。"""
    advance_ids = {
        entry.source_id for entry in entries
        if entry.source_type == EntityType.PERSONAL_ADVANCE.value and entry.source_id
    }
    if not advance_ids:
        return {}
    rows = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.id.in_(advance_ids),
    ).all()
    return {row.id: row.advance_no for row in rows}


def _vouchers(db: Session, entries) -> dict[int, AccountMove]:
    """归集行引用的凭证对象：日期给跨期台账排序用，来源类型用来分辨「沿用」与「新建」。"""
    voucher_ids = {entry.voucher_ref for entry in entries if entry.voucher_ref}
    if not voucher_ids:
        return {}
    return {row.id: row for row in db.query(AccountMove).filter(
        AccountMove.id.in_(voucher_ids)).all()}


def _voucher_label(entry, voucher) -> str:
    """这张归集行的成本凭证出自谁——沿用别的单据，还是本行自己新建（#252 验收 5）。

    判据读凭证自己的来源，不读归集行的 source_type：通用通道伪装的垫付引用正是
    「source_type 说垫付、凭证却是本行新建」，只看前者在界面上就同形、防不住。
    """
    if entry.voucher_ref is None:
        return "未挂凭证"
    if voucher is None:
        return f"凭证 #{entry.voucher_ref} 查不到"
    origin = _VOUCHER_ORIGIN_LABELS.get(voucher.source_type, "凭证来源未登记")
    return f"{origin} #{voucher.id}"


def _entry_row(entry, project, transfer_map, advance_nos, vouchers) -> dict:
    ref = SourceRef.of(entry.source_type, entry.source_id)
    advance_no = advance_nos.get(ref.source_id) if ref and ref.matches(
        EntityType.PERSONAL_ADVANCE) else None
    source_label = None
    if ref is not None:
        label = _SOURCE_LABELS.get(ref.source_type, ref.source_type)
        source_label = f"{label} {advance_no}" if advance_no else f"{label} #{ref.source_id}"
    voucher = vouchers.get(entry.voucher_ref) if entry.voucher_ref else None
    transfer_id = transfer_map.get(entry.id)
    return {
        "id": entry.id,
        "entry_type": entry.entry_type,
        "amount": float(_entry_amount_strict(entry, project.name).quantize(Q2, rounding=ROUND_HALF_UP)),
        "transferred": transfer_id is not None,
        "transfer_id": transfer_id,
        "source": ref.to_dict() if ref is not None else None,
        "source_label": source_label,
        "advance_no": advance_no,
        "voucher_ref": entry.voucher_ref,
        "voucher_date": voucher.date_l1.isoformat() if voucher and voucher.date_l1 else None,
        "voucher_label": _voucher_label(entry, voucher),
        "notes": entry.notes or "",
        # 无票硬件这条线的行在台账上要显眼：金额与日期是暂估，「一批」不是已核实台数。
        "pending_details": needs_pending_details(entry.entry_type),
        "pending_details_label": (PENDING_DETAILS_LABEL
                                  if needs_pending_details(entry.entry_type) else None),
    }


def _transfer_row(batch, project) -> dict:
    """结转批次一行：批次金额与明细行金额都走真相源严格读法。"""
    batch_amount = _strict_amount(
        batch.amount_l1, "project_cost_transfer.amount_l1",
        f"项目「{project.name}」结转批次 #{batch.id} 的结转金额").quantize(Q2, rounding=ROUND_HALF_UP)
    return {
        "id": batch.id,
        "transfer_date": batch.transfer_date.isoformat() if batch.transfer_date else None,
        "amount": float(batch_amount),
        "entry_count": batch.entry_count,
        "status": batch.status,
        "voucher_ref": batch.voucher_ref,
        "notes": batch.notes or "",
        "entries": [
            {
                "entry_id": item.project_cost_entry_id,
                "entry_type": item.cost_entry.entry_type if item.cost_entry else None,
                "amount": float(_strict_amount(
                    item.amount_l1, "project_cost_transfer_item.amount_l1",
                    f"项目「{project.name}」结转批次 #{batch.id} 明细行 "
                    f"ID={item.id} 的结转金额").quantize(Q2, rounding=ROUND_HALF_UP)),
            }
            for item in batch.items
        ],
    }


@router.get('')
def list_projects(
    status: Optional[str] = Query(None, description="状态过滤：active/closed（真相源 enums.ProjectStatus）"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """项目列表：每行给未结转金额（共用结转判据）与已结转金额（= 总额 − 未结转）。"""
    if status is not None and status not in PROJECT_STATUS_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "项目状态过滤只能是：" + legal_values_text(PROJECT_STATUS_VALUES)},
        )

    query = db.query(models.Project).filter(models.Project.account_id == account_id)
    if status is not None:
        query = query.filter(models.Project.status == status)
    projects = query.order_by(models.Project.id).all()

    items = []
    totals = {"collected_total": Decimal("0"), "transferred_total": Decimal("0"),
              "unclosed_total": Decimal("0")}
    for project in projects:
        collected, transferred, unclosed = _project_amounts(db, account_id, project)
        totals["collected_total"] += collected
        totals["transferred_total"] += transferred
        totals["unclosed_total"] += unclosed
        items.append({
            "id": project.id,
            "name": project.name,
            "status": project.status,
            "created_at": project.created_at.isoformat() if project.created_at else None,
            "collected_total": float(collected),
            "unclosed_amount": float(unclosed),
            "transferred_amount": float(transferred),
        })
    return {
        "total": len(items),
        "items": items,
        "totals": {key: float(value.quantize(Q2, rounding=ROUND_HALF_UP)) for key, value in totals.items()},
    }


@router.get('/collectable-advances')
def list_collectable_advances(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """可关联到项目成本的硬件垫付单候选（#290）。

    「关联已有硬件垫付」入口要求用户从真实垫付单里选，不能手填金额或单据号——所以候选清单
    必须由后端按可引用的硬条件筛出来（本账本、未冲红、借方 4001、有已过账凭证、尚未被任何
    归集行引用），并带上金额、日期与凭证号，让界面直接显示「关联哪张、沿用哪张凭证」。

    被引用过的垫付单不再出现在候选里：一张垫付单按原额只能归集一次，重复关联会被
    PROJECT_COST_SOURCE_COLLECTED 拒绝，界面不该把它列成可选项。
    """
    ledger_id = ensure_ledger_id(db, account_id)
    collected = {
        row.source_id: row.id for row in db.query(
            models.ProjectCostEntry.source_id, models.ProjectCostEntry.id).filter(
            models.ProjectCostEntry.account_id == account_id,
            models.ProjectCostEntry.source_type == EntityType.PERSONAL_ADVANCE.value,
        ).all()
    }
    advances = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.debit_account_code == PRODUCTION_COST,
        models.PersonalAdvance.is_reversed == False,  # noqa: E712 - 冲红的垫付单凭证不再生效
    ).order_by(models.PersonalAdvance.id).all()
    vouchers = {
        row.source_id: row.id for row in db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.PERSONAL_ADVANCE.value,
            AccountMove.is_reversal == False,  # noqa: E712 - 只认正向垫付凭证
        ).all()
    }

    items = []
    for advance in advances:
        if advance.amount_l1 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "personal_advance.amount_l1",
                      "field_label": f"个人垫付单 {advance.advance_no} 的垫付金额"},
            )
        items.append({
            "id": advance.id,
            "advance_no": advance.advance_no,
            "advancer_name": advance.advancer_name,
            "amount": float(_d(advance.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)),
            "advance_date": (advance.advance_date_l1.isoformat()
                             if advance.advance_date_l1 else None),
            "description": advance.description or "",
            "voucher_ref": vouchers.get(advance.id),
            "collected_entry_id": collected.get(advance.id),
            "collectable": advance.id not in collected and advance.id in vouchers,
        })
    return {
        "total": len(items),
        "items": items,
        "note": (f"只列借方为 {PRODUCTION_COST} 生产成本、未冲红、有已过账凭证的垫付单；"
                 "已关联过的不再可选（一张垫付单按原额只归集一次）"),
    }


@router.get('/{project_id}/cost-entries')
def list_project_cost_entries(
    project_id: int,
    transferred: Optional[bool] = Query(
        None, description="只看未结转（false）或已结转（true）；缺省返回全部归集行"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """归集台账：按项目逐行列出归集成本、来源单据与结转去向。"""
    project = _require_project(db, account_id, project_id)
    entries = _project_entries(db, account_id, project.id)
    transfer_map = posted_entry_transfer_ids(db, account_id)
    if transferred is not None:
        entries = [e for e in entries if (e.id in transfer_map) == transferred]

    advance_nos = _advance_nos(db, account_id, entries)
    vouchers = _vouchers(db, entries)
    rows = [_entry_row(entry, project, transfer_map, advance_nos, vouchers)
            for entry in entries]
    collected, transferred_total, unclosed = _project_amounts(db, account_id, project)
    return {
        "project_id": project.id,
        "project_name": project.name,
        "status": project.status,
        "total": len(rows),
        "items": rows,
        "totals": {
            "collected_total": float(collected),
            "transferred_total": float(transferred_total),
            "unclosed_amount": float(unclosed),
        },
    }


@router.get('/{project_id}/transfers')
def list_project_transfers(
    project_id: int,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """结转台账：按批次列出结转了哪些归集行，并给 4001 期末余额与已结转/未结转拆分。

    红冲批次保留呈现（status=reversed），其关联行仍算未结转——判据与结转命令一致。
    4001 期末借方余额取总账累计（与月结「未结转项目」提示同一余额读法），
    by_project 把这份余额按项目拆开，账面余额与台账未结转合计对不上时两套数字都在，可直接核对。
    """
    project = _require_project(db, account_id, project_id)
    batches = db.query(models.ProjectCostTransfer).filter(
        models.ProjectCostTransfer.account_id == account_id,
        models.ProjectCostTransfer.project_id == project.id,
    ).order_by(models.ProjectCostTransfer.transfer_date, models.ProjectCostTransfer.id).all()

    rows = [_transfer_row(batch, project) for batch in batches]

    by_project = []
    for each in db.query(models.Project).filter(
            models.Project.account_id == account_id).order_by(models.Project.id).all():
        collected, transferred_total, unclosed = _project_amounts(db, account_id, each)
        by_project.append({
            "project_id": each.id,
            "project_name": each.name,
            "collected_total": float(collected),
            "transferred_total": float(transferred_total),
            "unclosed_amount": float(unclosed),
        })

    ledger = db.query(Ledger).join(
        models.Account, Ledger.code == models.Account.code
    ).filter(models.Account.id == account_id).first()
    if ledger is None:
        production_cost_balance = None
    else:
        balances = list_subaccount_balances(
            db, ledger, PRODUCTION_COST, datetime.now())
        production_cost_balance = float(
            sum((signed_by_side(debit, credit, 'debit')
                 for _, debit, credit in balances), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP))

    collected, transferred_total, unclosed = _project_amounts(db, account_id, project)
    return {
        "project_id": project.id,
        "project_name": project.name,
        "status": project.status,
        "total": len(rows),
        "items": rows,
        "balance": {
            "collected_total": float(collected),
            "transferred_total": float(transferred_total),
            "unclosed_amount": float(unclosed),
            "production_cost": {
                "account_code": PRODUCTION_COST,
                "closing_debit_balance": production_cost_balance,
                "by_project": by_project,
            },
        },
    }
