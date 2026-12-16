"""MCP 项目主档更新：改名、改状态、撞名拒绝。

判据：与网页 PUT /api/projects/{id} 同一命令入口；改名受同账套唯一约束；
改状态只动主档标记，不动已归集行与已结转凭证。
"""
import uuid

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id

NEW_TOOLS = ("update_project",)


@pytest.fixture
def mcp(client, fresh_tables, db):
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _project(tools, name=None, status="active"):
    return tools.create_project({
        "name": name or f"虚构项目-{uuid.uuid4().hex[:6]}",
        "status": status,
    })["result"]["entity_id"]


class Test工具契约:
    def test_更新工具已登记且参数从模型派生(self, mcp):
        tools, _ = mcp
        missing = assert_tools_registered(tools, NEW_TOOLS)
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

        schema = next(t for t in tools.TOOL_TEMPLATES
                      if t["name"] == "update_project")["inputSchema"]
        assert schema["required"] == ["project_id"]
        fields = schema["properties"]
        assert set(fields) == {"project_id", "name", "status", "dry_run"}
        assert fields["dry_run"]["type"] == "boolean"
        assert fields["dry_run"]["default"] is False
        assert fields["dry_run"]["description"] == tools._DRY_RUN_TOOL_SENTENCE


class Test项目更新:
    def test_改状态为已关闭(self, mcp):
        tools, db = mcp
        project_id = _project(tools)

        updated = tools.update_project({"project_id": project_id, "status": "closed"})
        assert updated["ok"] is True, updated

        db.expire_all()
        row = db.query(models.Project).filter(models.Project.id == project_id).first()
        assert row.status == "closed"

    def test_改名成功(self, mcp):
        tools, db = mcp
        project_id = _project(tools)
        new_name = f"改名后-{uuid.uuid4().hex[:6]}"

        tools.update_project({"project_id": project_id, "name": new_name})

        db.expire_all()
        row = db.query(models.Project).filter(models.Project.id == project_id).first()
        assert row.name == new_name

    def test_改名撞同账套其它项目明确拒绝(self, mcp):
        """同账套项目名唯一：撞名拒绝，不自动加后缀。"""
        tools, _ = mcp
        first_name = f"甲项目-{uuid.uuid4().hex[:6]}"
        _project(tools, name=first_name)
        second = _project(tools, name=f"乙项目-{uuid.uuid4().hex[:6]}")

        with pytest.raises(BusinessError) as dup:
            tools.update_project({"project_id": second, "name": first_name})
        assert dup.value.code == ErrorCode.PROJECT_NAME_DUPLICATE

    def test_一项都不改明确拒绝(self, mcp):
        """name 与 status 都缺：明确拒绝，不静默成功。"""
        tools, _ = mcp
        project_id = _project(tools)
        with pytest.raises(BusinessError) as empty:
            tools.update_project({"project_id": project_id})
        assert empty.value.code == ErrorCode.VALIDATION_ERROR

    def test_项目不存在明确拒绝(self, mcp):
        tools, _ = mcp
        with pytest.raises(BusinessError) as not_found:
            tools.update_project({"project_id": 999999, "status": "closed"})
        assert not_found.value.code == ErrorCode.PROJECT_NOT_FOUND
