"""纳税人身份切换：走命令层（确认闸 + 审计），且不许改到已申报期间之前。

身份是按日分段的：生效日落在已申报属期之内或之前，会让该属期按新身份重算，
已申报税额与重算结果就对不上，差额说不出来源。这条判据就是挡这个。
"""
from datetime import date

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, headers
from test_support.command_session import signed_in
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
from tests.integration.test_command_contract_replay_378 import _dispatch
from tests.integration.test_mcp_protocol_layer import approve_card, mcp  # noqa: F401
from tests.integration.test_source_history_protected_deletions import _snap


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始：dispatch 会真实提交，不重建就会互相污染。"""
    yield


def _history(db, account_id):
    db.rollback()
    return (db.query(models.TaxpayerTypeHistory)
            .filter(models.TaxpayerTypeHistory.account_id == account_id)
            .order_by(models.TaxpayerTypeHistory.effective_date.asc(),
                      models.TaxpayerTypeHistory.id.asc())
            .all())


def _declare_vat(client, period):
    response = client.post("/api/tax/declare", json={
        "period": period,
        "declared_vat_l1": "100.00",
        "declared_at": "2026-10-08T00:00:00",
        "source_evidence": "虚构：电子税务局申报回执",
    }, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


class Test切换落库与留痕:
    def test_切换写入身份历史并记审计(self, client, db):
        import database
        from commands.base import dispatch
        from commands.taxpayer_commands import SwitchTaxpayerType

        account_id = get_account_id()
        command = SwitchTaxpayerType(
            account_id=account_id, operator="user",
            taxpayer_type="general", effective_date="2026-06-17", basis="合成主管机关身份通知")
        # 匿名真实会话不能改变身份；授权拒绝不能代替实际身份业务校验。
        before = _snap(db)
        with database.SessionLocal() as actual, pytest.raises(BusinessError) as denied:
            assert actual.get_bind().url == db.get_bind().url
            dispatch(command, actual)
        assert denied.value.code is ErrorCode.AUTH_REQUIRED
        assert _snap(db) == before
        with signed_in(db, account_id):
            result = _dispatch(command, db)

        assert result["changed"] is True
        assert result["new_type"] == "general"
        rows = _history(db, account_id)
        assert rows[-1].taxpayer_type_l3 == "general"
        assert rows[-1].effective_date == date(2026, 6, 17)

        log = (db.query(models.OperationLog)
               .filter(models.OperationLog.entity_type == "taxpayer_identity")
               .order_by(models.OperationLog.id.desc()).first())
        assert log is not None, "身份切换必须有审计日志"
        assert "一般纳税人" in log.detail and "2026-06-17" in log.detail

    def test_类型未变不产生新记录(self, client, db):
        from commands.taxpayer_commands import SwitchTaxpayerType

        account_id = get_account_id()
        with signed_in(db, account_id):
            before = len(_history(db, account_id))
            snapshot = _snap(db)
            audits = db.query(models.OperationLog).filter_by(account_id=account_id,
                entity_type="taxpayer_identity").count()
            db.rollback()
            result = _dispatch(SwitchTaxpayerType(
                account_id=account_id, operator="user",
                taxpayer_type="small_scale", effective_date="2026-06-17", basis="合成主管机关身份通知"), db)
            assert _snap(db) == snapshot
            assert db.query(models.OperationLog).filter_by(account_id=account_id,
                entity_type="taxpayer_identity").count() == audits
        assert result["changed"] is False
        assert len(_history(db, account_id)) == before

    def test_允许切回去且每次都留一条(self, client, db):
        """小规模 → 一般 → 小规模：允许回切，两次都留痕（不覆盖历史）。"""
        from commands.taxpayer_commands import SwitchTaxpayerType

        account_id = get_account_id()
        with signed_in(db, account_id):
            first = _dispatch(SwitchTaxpayerType(account_id=account_id, operator="user",
                                                taxpayer_type="general",
                                                effective_date="2026-06-17", basis="合成主管机关身份通知"), db)
            second = _dispatch(SwitchTaxpayerType(account_id=account_id, operator="user",
                                                 taxpayer_type="small_scale",
                                                 effective_date="2026-11-01", basis="合成主管机关身份通知"), db)
        assert first["changed"] is True and second["changed"] is True

        rows = _history(db, account_id)
        assert [row.taxpayer_type_l3 for row in rows[-2:]] == ["general", "small_scale"]
        assert [row.effective_date for row in rows[-2:]] == [
            date(2026, 6, 17), date(2026, 11, 1)]


class Test已申报期间不许挪:
    def test_生效日落在已申报属期内被拒(self, client, db):
        from commands.taxpayer_commands import SwitchTaxpayerType

        _declare_vat(client, "2026-Q3")          # 属期 2026-07-01 ~ 2026-09-30
        with signed_in(db, get_account_id()):
            before = _snap(db)
            with pytest.raises(BusinessError) as failure:
                _dispatch(SwitchTaxpayerType(
                    account_id=get_account_id(), operator="user",
                    taxpayer_type="general", effective_date="2026-08-15", basis="合成主管机关身份通知"), db)
            assert _snap(db) == before
        assert failure.value.code.value == "VALIDATION_ERROR"
        assert "已申报" in failure.value.message
        assert failure.value.data["latest_declared_period_end"] == "2026-09-30"

        # 整笔拒绝：不写历史行
        assert all(row.taxpayer_type_l3 != "general" for row in _history(db, get_account_id()))

    def test_生效日等于已申报属期末日也被拒(self, client, db):
        """边界取闭：属期最后一天改身份，该属期内部口径照样会变。"""
        from commands.taxpayer_commands import SwitchTaxpayerType

        _declare_vat(client, "2026-Q3")
        with signed_in(db, get_account_id()):
            before = _snap(db)
            with pytest.raises(BusinessError) as failure:
                _dispatch(SwitchTaxpayerType(
                    account_id=get_account_id(), operator="user",
                    taxpayer_type="general", effective_date="2026-09-30", basis="合成主管机关身份通知"), db)
            assert _snap(db) == before
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "不晚于已申报属期末日" in failure.value.message

    def test_生效日晚于已申报属期允许(self, client, db):
        from commands.taxpayer_commands import SwitchTaxpayerType

        _declare_vat(client, "2026-Q3")
        with signed_in(db, get_account_id()):
            result = _dispatch(SwitchTaxpayerType(
                account_id=get_account_id(), operator="user",
                taxpayer_type="general", effective_date="2026-10-01", basis="合成主管机关身份通知"), db)
        assert result["changed"] is True
        rows = _history(db, get_account_id())
        assert rows[-1].effective_date == date(2026, 10, 1)
        assert rows[-1].taxpayer_type_l3 == "general"


class TestAI切换要人确认:
    @pytest.fixture(autouse=True)
    def _no_auto_confirm(self):
        from commands import confirmation

        token = confirmation._auto_confirm.set(False)
        try:
            yield
        finally:
            confirmation._auto_confirm.reset(token)

    @pytest.fixture(autouse=True)
    def _approval_frontend_session(self, client, mcp):
        # 在业务快照前建立真实网页审批会话；否则 TestClient 首次 HTTP
        # 批准时会额外签发自己的测试登录令牌，影响 user_tokens 的零写比较。
        # 用实际待确认列表读取初始化，不忽略认证表或以裸库造批准。
        response = client.get("/api/confirm/pending", headers=headers())
        assert response.status_code == 200, response.text
        assert response.json()["pending"] == []

    def test_未确认时不改身份(self, mcp, approve_card):
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        before = len(_history(db, get_account_id()))
        snapshot = _snap(db)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.switch_taxpayer_type({"taxpayer_type": "general",
                                        "effective_date": "2026-06-17", "basis": "合成主管机关身份通知"})
        assert "一般纳税人" in pending.value.summary or "纳税人身份" in pending.value.summary
        assert "合成主管机关身份通知" in pending.value.summary

        assert len(_history(db, get_account_id())) == before
        assert _snap(db) == snapshot

        assert approve_card(pending.value.token)
        assert _snap(db) == snapshot
        result = tools.switch_taxpayer_type({
            "taxpayer_type": "general", "effective_date": "2026-06-17", "basis": "合成主管机关身份通知",
            "confirm_token": pending.value.token,
        })
        assert result["ok"] is True
        assert result["result"]["changed"] is True
        assert _history(db, get_account_id())[-1].taxpayer_type_l3 == "general"
        assert len(_history(db, get_account_id())) == before + 1

    def test_批准后换个日期重试不放行(self, mcp, approve_card):
        """令牌绑定参数：用户批的是 6-17 生效，不能拿去按 11-01 生效执行。"""
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        before = _snap(db)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.switch_taxpayer_type({"taxpayer_type": "general",
                                        "effective_date": "2026-06-17", "basis": "合成主管机关身份通知"})
        assert _snap(db) == before
        assert approve_card(pending.value.token)
        assert _snap(db) == before

        with pytest.raises(ConfirmationRequired) as changed:
            tools.switch_taxpayer_type({"taxpayer_type": "general",
                                        "effective_date": "2026-11-01", "basis": "合成主管机关身份通知",
                                        "confirm_token": pending.value.token})
        assert changed.value.token != pending.value.token
        assert _snap(db) == before
        assert all(row.effective_date != date(2026, 11, 1)
                   for row in _history(db, get_account_id()))
        original = tools.switch_taxpayer_type({"taxpayer_type": "general",
            "effective_date": "2026-06-17", "basis": "合成主管机关身份通知",
            "confirm_token": pending.value.token})
        assert original["ok"] is True and original["result"]["changed"] is True
        assert _history(db, get_account_id())[-1].effective_date == date(2026, 6, 17)


    def test_审批后换依据不能消费旧批准(self, mcp, approve_card):
        from commands.confirmation import ConfirmationRequired
        tools, db = mcp
        before = _snap(db)
        with pytest.raises(ConfirmationRequired) as requested:
            tools.switch_taxpayer_type({"taxpayer_type": "general", "effective_date": "2026-06-17",
                                        "basis": "合成通知A"})
        assert _snap(db) == before
        assert approve_card(requested.value.token)
        assert _snap(db) == before
        with pytest.raises(ConfirmationRequired) as changed:
            tools.switch_taxpayer_type({"taxpayer_type": "general", "effective_date": "2026-06-17",
                                        "basis": "合成通知B", "confirm_token": requested.value.token})
        assert changed.value.token != requested.value.token
        assert _snap(db) == before
        assert all(row.taxpayer_type_l3 != "general" for row in _history(db, get_account_id()))
        original = tools.switch_taxpayer_type({"taxpayer_type": "general",
            "effective_date": "2026-06-17", "basis": "合成通知A",
            "confirm_token": requested.value.token})
        assert original["ok"] is True and original["result"]["changed"] is True
        row = _history(db, get_account_id())[-1]
        assert row.taxpayer_type_l3 == "general" and row.basis == "合成通知A"
