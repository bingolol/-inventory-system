"""#195 附加税级联重跑月结失败不得静默报成功

修复前：_cascade_fix 里 close_period(force=True) 抛任意异常只记日志不 raise，
接口仍返回成功 → 所得税调整凭证已入账、4103 未分配利润却仍按旧损益结转，
资产负债表权益与利润表净利润不勾稽。
"""
import pytest
from datetime import date

from commands.tax_declaration_commands import _cascade_fix
from finance_integration import get_or_create_ledger_id
from finance_orchestrator import FinanceOrchestrator
from helpers import make_headers
from models_finance import AccountMove, SurchargeDeclaration
from operation_result import EntityType

HEADERS = make_headers("user")

SURCHARGE_BODY = {
    "period": "2026-Q2",
    "urban_construction_tax_l1": 15.89,
    "education_surcharge_l1": 6.81,
    "local_education_surcharge_l1": 4.54,
}


def seed_period_close_move(db, period="2026-06"):
    """让 _cascade_fix 走进「已有 period_close 凭证 → 重跑」分支。"""
    ledger_id = get_or_create_ledger_id(db, 1)
    year, month = period.split("-")
    db.add(AccountMove(
        ledger_id=ledger_id,
        move_type=EntityType.PERIOD_CLOSE.value,
        name=f"CLOSE-{period}",
        date_l1=date(int(year), int(month), 28),
        state="posted",
        source_type=EntityType.PERIOD_CLOSE.value,
        source_id=1,
    ))
    db.commit()


def boom(self, period, force=False):
    raise RuntimeError("月结引擎重跑失败")


class TestCascadeFixReraises:

    def test_rerun_failure_propagates(self, client, db, monkeypatch):
        seed_period_close_move(db)
        monkeypatch.setattr(FinanceOrchestrator, "close_period", boom)

        with pytest.raises(RuntimeError):
            _cascade_fix(db, 1, "2026-06")

    def test_rerun_success_marks_result(self, client, db, monkeypatch):
        """正常路径仍要写 period_close_rerun=True，防止把「报错」改成「静默跳过」。"""
        seed_period_close_move(db)
        monkeypatch.setattr(FinanceOrchestrator, "close_period",
                            lambda self, period, force=False: None)

        result = _cascade_fix(db, 1, "2026-06")
        assert result["period_close_rerun"] is True


class TestSurchargeDeclarationRollsBack:

    def test_failed_rerun_fails_request_and_rolls_back(self, client, db, monkeypatch):
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text
        seed_period_close_move(db)
        monkeypatch.setattr(FinanceOrchestrator, "close_period", boom)

        with pytest.raises(RuntimeError):
            client.post("/api/tax/surcharge-declaration", json=SURCHARGE_BODY, headers=HEADERS)

        assert db.query(SurchargeDeclaration).filter(
            SurchargeDeclaration.period == "2026-Q2").first() is None, \
            "重跑失败时附加税申报不得留下记录"
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.TAX_SURCHARGE.value).first() is None, \
            "重跑失败时附加税凭证不得入账"
