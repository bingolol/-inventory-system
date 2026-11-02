"""项目主档、领用、成本归集与完工结转入口（#165/#166/#183）。

- GET    /api/projects              项目列表（status 过滤；每行给未结转/已结转金额）
- POST   /api/projects              创建项目主档（#183；同账套重名明确拒绝）
- POST   /api/projects/issues       硬件领用出库（库存 → 4001）
- POST   /api/projects/cost-entries 外包/人工无票归集行（借 4001 / 贷付款通道）
- POST   /api/projects/transfers    完工结转（借 6401 / 贷 4001，整项目或按批次勾选）
- POST   /api/projects/transfers/reverse 红冲一次结转（归集行重新未结转，凭证/明细保留）

列表的"未结转金额"复用 project_transfer_commands.get_unclosed_project_entries
（其内部即 consumed_entry_ids 判据），"已结转金额" = 归集总额 − 未结转，
不在别处另写第二套"已结转"定义（单一真相源红线）。
"""

from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

import models
from account_dep import get_account_id
from commands.project_commands import (
    CreateProject, CreateProjectCostEntry, CreateProjectIssue,
)
from commands.project_transfer_commands import (
    ReverseProjectCostTransfer, TransferProjectCost, get_unclosed_project_entries,
)
from database import get_db
from enums import PROJECT_STATUS_VALUES
from errors import BusinessError, ErrorCode, legal_values_text
from routers._commands import dispatch_endpoint
from schemas.project import (
    ProjectCostEntryCreate, ProjectCostTransferCreate, ProjectCostTransferReverse,
    ProjectCreate, ProjectIssueCreate,
)
from utils import Q2, _d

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


def _entry_amount_strict(entry, project_name: str) -> Decimal:
    """归集行金额是台账真相源；缺值一律拒绝，不用 0 或别的字段顶替（G-40）。"""
    if entry.amount_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "project_cost_entry.amount_l1",
                  "field_label": f"项目「{project_name}」归集行 ID={entry.id} 的归集金额"},
        )
    return _d(entry.amount_l1)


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
    for project in projects:
        unclosed = get_unclosed_project_entries(db, account_id, project.id)
        unclosed_amount = sum((_entry_amount_strict(e, project.name) for e in unclosed),
                              Decimal("0")).quantize(Q2)
        all_entries = db.query(models.ProjectCostEntry).filter(
            models.ProjectCostEntry.account_id == account_id,
            models.ProjectCostEntry.project_id == project.id,
        ).order_by(models.ProjectCostEntry.id).all()
        collected_total = sum((_entry_amount_strict(e, project.name) for e in all_entries),
                              Decimal("0")).quantize(Q2)
        items.append({
            "id": project.id,
            "name": project.name,
            "status": project.status,
            "created_at": project.created_at.isoformat() if project.created_at else None,
            "unclosed_amount": float(unclosed_amount),
            "transferred_amount": float(collected_total - unclosed_amount),
        })
    return {"total": len(items), "items": items}
