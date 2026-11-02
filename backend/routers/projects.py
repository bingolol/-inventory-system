"""项目领用与成本归集入口（#165）。

- POST /api/projects/issues        硬件领用出库（库存 → 4001）
- POST /api/projects/cost-entries  外包/人工无票归集行（借 4001 / 贷付款通道）
"""

from fastapi import APIRouter

from commands.project_commands import CreateProjectCostEntry, CreateProjectIssue
from routers._commands import dispatch_endpoint
from schemas.project import ProjectCostEntryCreate, ProjectIssueCreate

router = APIRouter()
router.add_api_route(
    '/issues', dispatch_endpoint(CreateProjectIssue, ProjectIssueCreate), methods=['POST'])
router.add_api_route(
    '/cost-entries', dispatch_endpoint(CreateProjectCostEntry, ProjectCostEntryCreate),
    methods=['POST'])
