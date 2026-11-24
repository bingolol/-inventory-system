"""#373 个人流水写操作审计：三命令各留一条可回查的 OperationLog。

判据：
- 新建、更新、删除都产生 OperationLog，含账本、实体类型、动作、实体标识与操作人；
- 更新按「旧行作废 + 新行重建」实现，日志能回查到「哪一行被哪一行取代」；
- 失败事务不残留业务日志；成功重放（同键）不重复记日志——本族无幂等键，
  对应判据落在「同一请求不重复派发」；
- Handler 不自行调用 log_op：审计走声明单的 audit 回调，由 dispatch 落库。

变异：「摘掉 audit 回调 → 三命令全部无日志 → 用例红」。
"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

import models
from commands.base import dispatch
from commands.contract import declared_contract
from commands.personal_commands import (
    CreatePersonalTransaction, DeletePersonalTransaction,
    PERSONAL_TRANSACTION, UpdatePersonalTransaction,
)
from errors import BusinessError

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _payload(**overrides):
    payload = {
        "type": "expense", "amount": "88.00", "category": "餐饮",
        "description": f"虚构个人流水-{uuid.uuid4().hex[:6]}",
        "date": "2026-06-15",
    }
    payload.update(overrides)
    return payload


def _logs(db, entity_id):
    return (db.query(models.OperationLog)
            .filter(models.OperationLog.entity_type == PERSONAL_TRANSACTION,
                    models.OperationLog.entity_id == entity_id)
            .order_by(models.OperationLog.id).all())


class TestPersonalTransactionAudit:
    def test_create_writes_one_audit_record(self, db, client):
        created = client.post("/api/personal", json=_payload(), headers=HEADERS)
        assert created.status_code == 200, created.text
        tx_id = created.json()["id"]

        db.expire_all()
        logs = _logs(db, tx_id)
        assert len(logs) == 1, f"新建个人流水应恰好 1 条操作日志，实得 {len(logs)}"
        log = logs[0]
        assert log.operation == "create"
        assert log.account_id == 1
        assert log.operator, "操作人必须来自登录态，不能猜"
        assert "88.00" in log.detail and "餐饮" in log.detail, log.detail
        assert "2026-06-15" in log.detail, "日志要能回查到业务日期"

    def test_update_logs_replacement_between_two_rows(self, db, client):
        created = client.post("/api/personal", json=_payload(), headers=HEADERS)
        assert created.status_code == 200, created.text
        old_id = created.json()["id"]

        updated = client.put(f"/api/personal/{old_id}",
                             json={"amount": "99.00", "description": "改正后的说明"},
                             headers=HEADERS)
        assert updated.status_code == 200, updated.text
        new_id = updated.json()["id"]
        assert new_id != old_id, "更新按「旧行作废 + 新行重建」实现"

        db.expire_all()
        old_logs = _logs(db, old_id)
        new_logs = _logs(db, new_id)
        assert len(old_logs) == 1, "旧行保留它自己那条创建日志"
        assert len(new_logs) == 1, "新行要留一条更新日志"
        log = new_logs[0]
        assert log.operation == "update"
        assert f"#{old_id}" in log.detail and f"#{new_id}" in log.detail, log.detail
        assert "99.00" in log.detail, log.detail
        assert log.business_source == {
            "model": PERSONAL_TRANSACTION, "replaces_id": old_id}, log.business_source

        db.expire_all()
        assert db.get(models.PersonalTransaction, old_id).is_reversed is True
        assert db.get(models.PersonalTransaction, new_id).is_reversed is False

    def test_delete_logs_reversal_not_row_removal(self, db, client):
        created = client.post("/api/personal", json=_payload(), headers=HEADERS)
        assert created.status_code == 200, created.text
        tx_id = created.json()["id"]

        deleted = client.delete(f"/api/personal/{tx_id}", headers=HEADERS)
        assert deleted.status_code == 200, deleted.text

        db.expire_all()
        logs = _logs(db, tx_id)
        assert [log.operation for log in logs] == ["create", "delete"], \
            [(log.operation, log.detail) for log in logs]
        assert "作废" in logs[1].detail and "可回查" in logs[1].detail, logs[1].detail
        # 软删除：原行还在，审计轨迹可回查
        assert db.get(models.PersonalTransaction, tx_id).is_reversed is True

    def test_failed_create_leaves_no_business_row_or_log(self, db, client):
        before_tx = db.query(models.PersonalTransaction).count()
        before_logs = db.query(models.OperationLog).count()

        rejected = client.post("/api/personal",
                               json=_payload(category="随手写的类别"),
                               headers=HEADERS)
        assert rejected.status_code == 422, rejected.text

        db.expire_all()
        assert db.query(models.PersonalTransaction).count() == before_tx
        assert db.query(models.OperationLog).count() == before_logs, \
            "被拒的写入不得留痕"

    def test_update_of_missing_row_reports_not_found_without_log(self, db, client):
        before_logs = db.query(models.OperationLog).count()
        missing = client.put("/api/personal/999999", json={"amount": "1.00"},
                             headers=HEADERS)
        assert missing.status_code == 404, missing.text
        db.expire_all()
        assert db.query(models.OperationLog).count() == before_logs

    def test_delete_of_missing_row_reports_not_found_without_log(self, db, client):
        before_logs = db.query(models.OperationLog).count()
        missing = client.delete("/api/personal/999999", headers=HEADERS)
        assert missing.status_code == 404, missing.text
        db.expire_all()
        assert db.query(models.OperationLog).count() == before_logs

    def test_handlers_do_not_call_log_op_themselves(self):
        """审计走声明单回调：Handler 源码里不得再出现 log_op。"""
        import inspect
        from commands import personal_commands

        for cls in (personal_commands.CreatePersonalTransactionHandler,
                    personal_commands.UpdatePersonalTransactionHandler,
                    personal_commands.DeletePersonalTransactionHandler):
            source = inspect.getsource(cls)
            assert "log_op" not in source, \
                f"{cls.__name__} 自行写日志，绕过了 dispatch 的审计契约"

    def test_contracts_declare_audit_for_all_three(self):
        for cls in (CreatePersonalTransaction, UpdatePersonalTransaction,
                    DeletePersonalTransaction):
            contract = declared_contract(cls)
            assert contract is not None, f"{cls.__name__} 没交声明单"
            assert contract.audit is not None, f"{cls.__name__} 没声明审计回调"
            assert contract.validation, f"{cls.__name__} 没声明有序校验"


class TestPersonalCategorySingleSource:
    """分类合法性只有一处实现：命令契约的 category_in_direction 步骤。"""

    def test_create_rejects_category_from_the_other_direction(self, client):
        resp = client.post("/api/personal",
                           json=_payload(type="income", category="餐饮"),
                           headers=HEADERS)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "PERSONAL_CATEGORY_INVALID"

    def test_update_uses_original_direction_when_type_omitted(self, client, db):
        created = client.post("/api/personal", json=_payload(type="income",
                                                             category="工资"),
                              headers=HEADERS)
        assert created.status_code == 200, created.text
        tx_id = created.json()["id"]

        # 未传 type：按原行方向（income）判定，支出类别应被拒
        rejected = client.put(f"/api/personal/{tx_id}", json={"category": "餐饮"},
                              headers=HEADERS)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == "PERSONAL_CATEGORY_INVALID"

    def test_update_without_category_does_not_validate(self, client):
        """没改分类就不校验：只改说明不该被分类规则拦。"""
        created = client.post("/api/personal", json=_payload(), headers=HEADERS)
        assert created.status_code == 200, created.text
        tx_id = created.json()["id"]

        updated = client.put(f"/api/personal/{tx_id}",
                             json={"description": "只改说明"}, headers=HEADERS)
        assert updated.status_code == 200, updated.text
