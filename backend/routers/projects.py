"""项目领用、成本归集与完工结转入口（#165/#166）。

- POST /api/projects/issues           硬件领用出库（库存 → 4001）
- POST /api/projects/cost-entries     外包/人工无票归集行（借 4001 / 贷付款通道）
- POST /api/projects/transfers        完工结转（借 6401 / 贷 4001，整项目或按批次勾选）
- POST /api/projects/transfers/reverse 红冲一次结转（归集行重新未结转，凭证/明细保留）
"""

from fastapi import APIRouter

from commands.project_commands import CreateProjectCostEntry, CreateProjectIssue
from commands.project_transfer_commands import (
    ReverseProjectCostTransfer, TransferProjectCost,
)
from routers._commands import dispatch_endpoint
from schemas.project import (
    ProjectCostEntryCreate, ProjectCostTransferCreate, ProjectCostTransferReverse,
    ProjectIssueCreate,
)

router = APIRouter()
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
