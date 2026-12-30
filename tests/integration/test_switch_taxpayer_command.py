"""纳税人身份切换：走命令层（确认闸 + 审计），且不许改到已申报期间之前。

身份是按日分段的：生效日落在已申报属期之内或之前，会让该属期按新身份重算，
已申报税额与重算结果就对不上，差额说不出来源。这条判据就是挡这个。
"""
from datetime import date

import pytest

import models
from errors import BusinessError
from helpers import get_account_id, headers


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
        from commands.base import dispatch
        from commands.taxpayer_commands import SwitchTaxpayerType

        account_id = get_account_id()
        result = dispatch(SwitchTaxpayerType(
            account_id=account_id, operator="user",
            taxpayer_type="general", effective_date="2026-06-17", basis="合成主管机关身份通知"), db)
        db.commit()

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
        from commands.base import dispatch
        from commands.taxpayer_commands import SwitchTaxpayerType

        account_id = get_account_id()
        before = len(_history(db, account_id))
        result = dispatch(SwitchTaxpayerType(
            account_id=account_id, operator="user",
            taxpayer_type="small_scale", effective_date="2026-06-17", basis="合成主管机关身份通知"), db)
        assert result["changed"] is False
        assert len(_history(db, account_id)) == before

    def test_允许切回去且每次都留一条(self, client, db):
        """小规模 → 一般 → 小规模：允许回切，两次都留痕（不覆盖历史）。"""
        from commands.base import dispatch
        from commands.taxpayer_commands import SwitchTaxpayerType

        account_id = get_account_id()
        dispatch(SwitchTaxpayerType(account_id=account_id, operator="user",
                                    taxpayer_type="general",
                                    effective_date="2026-06-17", basis="合成主管机关身份通知"), db)
        dispatch(SwitchTaxpayerType(account_id=account_id, operator="user",
                                    taxpayer_type="small_scale",
                                    effective_date="2026-11-01", basis="合成主管机关身份通知"), db)
        db.commit()

        rows = _history(db, account_id)
        assert [row.taxpayer_type_l3 for row in rows[-2:]] == ["general", "small_scale"]
        assert [row.effective_date for row in rows[-2:]] == [
            date(2026, 6, 17), date(2026, 11, 1)]


class Test已申报期间不许挪:
    def test_生效日落在已申报属期内被拒(self, client, db):
        from commands.base import dispatch
        from commands.taxpayer_commands import SwitchTaxpayerType

        _declare_vat(client, "2026-Q3")          # 属期 2026-07-01 ~ 2026-09-30
        with pytest.raises(BusinessError) as failure:
            dispatch(SwitchTaxpayerType(
                account_id=get_account_id(), operator="user",
                taxpayer_type="general", effective_date="2026-08-15", basis="合成主管机关身份通知"), db)
        assert failure.value.code.value == "VALIDATION_ERROR"
        assert "已申报" in failure.value.message
        assert failure.value.data["latest_declared_period_end"] == "2026-09-30"

        # 整笔拒绝：不写历史行
        assert all(row.taxpayer_type_l3 != "general" for row in _history(db, get_account_id()))

    def test_生效日等于已申报属期末日也被拒(self, client, db):
        """边界取闭：属期最后一天改身份，该属期内部口径照样会变。"""
        from commands.base import dispatch
        from commands.taxpayer_commands import SwitchTaxpayerType

        _declare_vat(client, "2026-Q3")
        with pytest.raises(BusinessError) as failure:
            dispatch(SwitchTaxpayerType(
                account_id=get_account_id(), operator="user",
                taxpayer_type="general", effective_date="2026-09-30", basis="合成主管机关身份通知"), db)
        assert "不晚于已申报属期末日" in failure.value.message

    def test_生效日晚于已申报属期允许(self, client, db):
        from commands.base import dispatch
        from commands.taxpayer_commands import SwitchTaxpayerType

        _declare_vat(client, "2026-Q3")
        result = dispatch(SwitchTaxpayerType(
            account_id=get_account_id(), operator="user",
            taxpayer_type="general", effective_date="2026-10-01", basis="合成主管机关身份通知"), db)
        db.commit()
        assert result["changed"] is True


class TestAI切换要人确认:
    @pytest.fixture(autouse=True)
    def _no_auto_confirm(self):
        from commands import confirmation

        token = confirmation._auto_confirm.set(False)
        try:
            yield
        finally:
            confirmation._auto_confirm.reset(token)

    def _tools(self):
        from mcp_server import tools

        context = tools.get_connection_context({})
        selected = next(row for row in context["accounts"] if row["id"] == get_account_id())
        tools.set_current_account({"account_id": selected["id"], "ledger_uid": selected["ledger_uid"],
                                   "instance_id": context["identity"]["instance_id"]})
        return tools

    def test_未确认时不改身份(self, client, db):
        from commands.confirmation import ConfirmationRequired, pending_command_store

        tools = self._tools()
        with pytest.raises(ConfirmationRequired) as pending:
            tools.switch_taxpayer_type({"taxpayer_type": "general",
                                        "effective_date": "2026-06-17", "basis": "合成主管机关身份通知"})
        assert "一般纳税人" in pending.value.summary or "纳税人身份" in pending.value.summary
        assert "合成主管机关身份通知" in pending.value.summary

        db.rollback()
        before = len(_history(db, get_account_id()))
        assert len(_history(db, get_account_id())) == before

        pending_command_store.approve(pending.value.token)
        result = tools.switch_taxpayer_type({
            "taxpayer_type": "general", "effective_date": "2026-06-17", "basis": "合成主管机关身份通知",
            "confirm_token": pending.value.token,
        })
        assert result["ok"] is True
        assert result["result"]["changed"] is True
        assert _history(db, get_account_id())[-1].taxpayer_type_l3 == "general"

    def test_批准后换个日期重试不放行(self, client, db):
        """令牌绑定参数：用户批的是 6-17 生效，不能拿去按 11-01 生效执行。"""
        from commands.confirmation import ConfirmationRequired, pending_command_store

        tools = self._tools()
        with pytest.raises(ConfirmationRequired) as pending:
            tools.switch_taxpayer_type({"taxpayer_type": "general",
                                        "effective_date": "2026-06-17", "basis": "合成主管机关身份通知"})
        pending_command_store.approve(pending.value.token)

        with pytest.raises(ConfirmationRequired):
            tools.switch_taxpayer_type({"taxpayer_type": "general",
                                        "effective_date": "2026-11-01", "basis": "合成主管机关身份通知",
                                        "confirm_token": pending.value.token})
        db.rollback()
        assert all(row.effective_date != date(2026, 11, 1)
                   for row in _history(db, get_account_id()))


    def test_审批后换依据不能消费旧批准(self, client, db):
        from commands.confirmation import ConfirmationRequired, pending_command_store
        tools = self._tools()
        with pytest.raises(ConfirmationRequired) as requested:
            tools.switch_taxpayer_type({"taxpayer_type": "general", "effective_date": "2026-06-17",
                                        "basis": "合成通知A"})
        pending_command_store.approve(requested.value.token)
        with pytest.raises(ConfirmationRequired):
            tools.switch_taxpayer_type({"taxpayer_type": "general", "effective_date": "2026-06-17",
                                        "basis": "合成通知B", "confirm_token": requested.value.token})
        assert all(row.taxpayer_type_l3 != "general" for row in _history(db, get_account_id()))
