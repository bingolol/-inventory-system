"""#293 用工性质待核：命令层第二道闸（pydantic 可被直构绕过，先例 #252/#290）。

承重位是过账分支，闸门必须落在命令层：待核只许关联已有垫付单，
不能新开付款通道、不能代扣个税。
"""
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_support import command_session as command_fixtures

from commands.base import dispatch
from commands.project_commands import CreateProjectCostEntry
from services.project_reads import assert_pending_labor_shape
from enums import LaborEngagement, ProjectCostEntryType, ProjectStatus
from errors import BusinessError, ErrorCode
from models import Project, ProjectCostEntry
from tests.factories import ensure_default_account


db = command_fixtures.signed_db


def _project(db):
    ensure_default_account(db, account_id=1)
    project = Project(account_id=1, name=f"项目-{uuid.uuid4().hex[:8]}",
                      status=ProjectStatus.ACTIVE)
    db.add(project)
    db.commit()
    return project


def _data(**overrides):
    base = dict(
        entry_type=ProjectCostEntryType.LABOR,
        labor_engagement=LaborEngagement.PENDING,
        personal_advance_id=None,
        channel=None,
        withholding_tax_amount=Decimal("0"),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_gate_ignores_formal_engagements():
    for value in (LaborEngagement.ONE_OFF, LaborEngagement.LONG_TERM, None):
        assert assert_pending_labor_shape(_data(labor_engagement=value)) is None


@pytest.mark.parametrize("overrides", [
    {"channel": "payable"},
    {"personal_advance_id": 7, "channel": "payable"},
    {"personal_advance_id": 7, "withholding_tax_amount": Decimal("40.00")},
])
def test_pending_shape_gate_rejects_bypassing_pydantic(db, overrides):
    project = _project(db)
    data = _data(project_id=project.id, **overrides)
    with pytest.raises(BusinessError) as exc:
        dispatch(CreateProjectCostEntry(account_id=1, operator="user", data=data), db)
    assert exc.value.code == ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE
    db.rollback()
    assert db.query(ProjectCostEntry).count() == 0