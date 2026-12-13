"""小微资格事实三件套命令化：删除进确认闸，两侧同一条命令

资格事实行是所得税优惠判定的依据：它决定该属期算不算小型微利企业，进而决定
税率与减免。写错不报错，只会让税额安静地算错。因此新增/整行更新/删除统一走
命令层——同一处校验、同一处审计，不再由 HTTP 与 MCP 各复制一份。

删除另进确认闸：行删掉之后，「当时凭什么判是小微」就再也查不回来了。
"""
import pytest

import models
import models_finance
from errors import BusinessError, ErrorCode
from helpers import get_account_id, headers

_FACT = {
    "caliber": "prepayment",
    "year": 2027,
    "quarter": 1,
    "employee_count": 3,
    "asset_input_value": "0.18",
    "asset_input_unit": "万元",
    "verify_status": "pending_review",
}


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始：dispatch 会真实提交，不重建就会互相污染。"""
    yield


@pytest.fixture
def no_auto_confirm():
    """关掉「本轮视为用户已确认」的开关，闸才会真的拦。"""
    from commands import confirmation

    token = confirmation._auto_confirm.set(False)
    try:
        yield
    finally:
        confirmation._auto_confirm.reset(token)


def _tools():
    from mcp_server import tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    return tools


def _create(client, **overrides):
    payload = dict(_FACT)
    payload.update(overrides)
    response = client.post(
        f"/api/accounts/{get_account_id()}/qualification-facts",
        json=payload, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _fact_row(db, fact_id):
    db.expire_all()
    return db.query(models_finance.EntityQualificationFact).filter(
        models_finance.EntityQualificationFact.id == fact_id).first()


def _logs(db, operation=None):
    db.expire_all()
    query = db.query(models.OperationLog).filter(
        models.OperationLog.entity_type == "entity_qualification_fact")
    if operation:
        query = query.filter(models.OperationLog.operation == operation)
    return query.all()


class Test删除进确认闸:
    def test_未确认时不删并返回待确认(self, client, db, no_auto_confirm):
        from commands.confirmation import ConfirmationRequired, pending_command_store

        fact_id = _create(client)
        tools = _tools()

        with pytest.raises(ConfirmationRequired) as pending:
            tools.delete_qualification_fact({"fact_id": fact_id})

        assert _fact_row(db, fact_id) is not None, "未确认就删掉了"

        pending_command_store.approve(pending.value.token)
        result = tools.delete_qualification_fact({
            "fact_id": fact_id, "confirm_token": pending.value.token})
        assert result["ok"] is True
        assert _fact_row(db, fact_id) is None

    def test_摘要带真实行号而不是占位符(self, client, db, no_auto_confirm):
        from commands.confirmation import ConfirmationRequired

        fact_id = _create(client)
        with pytest.raises(ConfirmationRequired) as pending:
            _tools().delete_qualification_fact({"fact_id": fact_id})

        summary = pending.value.summary
        # 契约路径原先不做占位符替换，摘要会原样显示 {fact_id}
        assert f"#{fact_id}" in summary, summary
        assert "{" not in summary and "?" not in summary, summary

    def test_令牌不能跨行使用(self, client, db, no_auto_confirm):
        """确认的是 1 号行，不能拿去删 2 号行。"""
        from commands.confirmation import ConfirmationRequired, pending_command_store

        first = _create(client)
        second = _create(client, quarter=2)
        tools = _tools()

        with pytest.raises(ConfirmationRequired) as pending:
            tools.delete_qualification_fact({"fact_id": first})
        pending_command_store.approve(pending.value.token)

        with pytest.raises(ConfirmationRequired):
            tools.delete_qualification_fact({
                "fact_id": second, "confirm_token": pending.value.token})
        assert _fact_row(db, second) is not None

    def test_行不存在时先报不存在而不是先弹确认(self, client, db, no_auto_confirm):
        """确认框不能弹在一个已经不存在、也删不掉的目标上。"""
        with pytest.raises(BusinessError) as missing:
            _tools().delete_qualification_fact({"fact_id": 99999})
        assert missing.value.code is ErrorCode.QUALIFICATION_FACT_NOT_FOUND


def test_网页人工删除不被闸拦(client, db, no_auto_confirm):
    """人在网页上点删除就是确认，不该再弹一次确认框。"""
    fact_id = _create(client)
    response = client.delete(
        f"/api/accounts/{get_account_id()}/qualification-facts/{fact_id}",
        headers=headers())
    assert response.status_code == 200, response.text
    assert response.json()["deleted_fact_id"] == fact_id
    assert _fact_row(db, fact_id) is None


class Test字段名写错不许静默忽略:
    def test_MCP传未知字段被拒(self):
        with pytest.raises(BusinessError) as unknown:
            _tools().add_qualification_fact({**_FACT, "asset_input": "0.18"})
        assert unknown.value.code is ErrorCode.VALIDATION_ERROR
        fields = [item["field"] for item in unknown.value.data["fields"]]
        assert "asset_input" in fields, unknown.value.data

    def test_HTTP传未知字段被拒(self, client):
        response = client.post(
            f"/api/accounts/{get_account_id()}/qualification-facts",
            json={**_FACT, "asset_input": "0.18"}, headers=headers())
        assert response.status_code == 422, response.text

    def test_直接派发也走白名单(self, db):
        """绕过两个入口直接构造命令时，白名单是最后一道。"""
        from commands.base import dispatch
        from commands.qualification_commands import CreateQualificationFact

        with pytest.raises(BusinessError) as unknown:
            dispatch(CreateQualificationFact(
                account_id=get_account_id(), operator="user",
                changes={**_FACT, "asset_input": "0.18"}), db)
        assert unknown.value.code is ErrorCode.VALIDATION_ERROR
        assert unknown.value.data["unknown_fields"] == ["asset_input"]


class Test审计在一处出:
    def test_新增写操作日志且带换算结果(self, client, db):
        fact_id = _create(client)
        log = _logs(db, "create")[0]
        assert log.entity_id == fact_id
        assert "2027Q1" in log.detail
        assert "pending_review" in log.detail

    def test_更新日志记下旧属期与新属期(self, client, db):
        fact_id = _create(client)
        response = client.put(
            f"/api/accounts/{get_account_id()}/qualification-facts/{fact_id}",
            json={**_FACT, "quarter": 3}, headers=headers())
        assert response.status_code == 200, response.text

        log = _logs(db, "update")[0]
        assert "2027Q1" in log.detail and "2027Q3" in log.detail, log.detail
        assert "quarter" in log.detail

    def test_删除日志记下被删内容(self, client, db):
        """行没了，操作日志是唯一还能回答「删了什么」的地方。"""
        fact_id = _create(client)
        client.delete(
            f"/api/accounts/{get_account_id()}/qualification-facts/{fact_id}",
            headers=headers())

        log = _logs(db, "delete")[0]
        assert log.entity_id == fact_id
        assert "2027Q1" in log.detail
        assert "pending_review" in log.detail
        assert "员工数=3" in log.detail


class Test更新回执:
    def test_命令回执标出变更字段(self, client, db):
        from commands.base import dispatch
        from commands.qualification_commands import UpdateQualificationFact

        fact_id = _create(client)
        result = dispatch(UpdateQualificationFact(
            account_id=get_account_id(), operator="user", fact_id=fact_id,
            changes={**_FACT, "employee_count": 5}), db)
        assert result["changed_fields"] == ["employee_count"]
        assert "2027Q1 → 2027Q1" in result["audit_detail"]

        unchanged = dispatch(UpdateQualificationFact(
            account_id=get_account_id(), operator="user", fact_id=fact_id,
            changes={**_FACT, "employee_count": 5}), db)
        assert unchanged["changed_fields"] == []
        assert "无字段变化" in unchanged["audit_detail"]


class Test两侧同一条命令:
    def test_重复录入两侧同码(self, client):
        _create(client)
        http_error = client.post(
            f"/api/accounts/{get_account_id()}/qualification-facts",
            json=_FACT, headers=headers())
        assert http_error.status_code == 409, http_error.text
        assert http_error.json()["error"]["code"] == "QUALIFICATION_FACT_DUPLICATE"

        with pytest.raises(BusinessError) as mcp_error:
            _tools().add_qualification_fact(dict(_FACT))
        assert mcp_error.value.code is ErrorCode.QUALIFICATION_FACT_DUPLICATE

    def test_资产值与单位成对两侧同码(self, client):
        broken = {k: v for k, v in _FACT.items() if k != "asset_input_unit"}
        http_error = client.post(
            f"/api/accounts/{get_account_id()}/qualification-facts",
            json=broken, headers=headers())
        assert http_error.status_code == 422, http_error.text
        assert (http_error.json()["error"]["code"]
                == "QUALIFICATION_ASSET_INPUT_INVALID")

        with pytest.raises(BusinessError) as mcp_error:
            _tools().add_qualification_fact(dict(broken))
        assert mcp_error.value.code is ErrorCode.QUALIFICATION_ASSET_INPUT_INVALID
