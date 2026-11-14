"""P0-1 所得税资格待核闸门 — 小微资格未确认时计提/冲回不得自动入账。

判据（GT-D10 + 拍板口径）：
- 待核（从业人数/资产总额未采集）且测算差额非零 → 计提与冲回两个方向都阻断；
  以前年度补提（is_prior_year=True）同样阻断；附加税级联修正同闸（不确定不自动过账）。
- 待核且差额为 0（已计提额恰等参考值）→ 月结放行并完成损益结转，
  结果仍回显 income_tax_unconfirmed=True。
- 明确不符合（人数>300）→ 25% 正常口径计提放行，不算待核（GT-D10）。
- 失败事务无副作用：无 TAX_INCOME / VAT_TRANSFER_OUT / VAT_EXEMPTION 新凭证（回归#3）；
  月结的闸在 batch_depreciate 之前（先于一切凭证，P0-1 两道闸分别覆盖）。

注意：integration conftest 的库重置是类级（每个类独立 DB），场景之间不得共享
布置数据——每个用例自成一个类，避免利润叠加导致断言失真。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from account_codes import INCOME_TAX_PAYABLE
from commands.base import dispatch
from commands.month_end import MonthEndClose
from errors import BusinessError, ErrorCode
from helpers import make_headers
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from tests.factories import ensure_default_account
from tests.unit.test_engine_period_close import post_manual_move
from utils.period import period_hash

PERIOD = "2026-06"
CLOSE_DT = date(2026, 6, 30)
GATE_CODE = ErrorCode.INCOME_TAX_QUALIFICATION_PENDING
BLOCKED_SOURCE_TYPES = (
    EntityType.TAX_INCOME.value,
    EntityType.TAX_INCOME_REVERSAL.value,
    EntityType.TAX_INCOME_PRIOR_YEAR.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value,
    EntityType.VAT_TRANSFER_OUT.value,
    EntityType.VAT_EXEMPTION.value,
)


def _make_pending(db, account_id=1):
    """人数/资产清空 → 小微资格待核（GT-D10：缺采集不代填 0）。"""
    acc = ensure_default_account(db, account_id=account_id)
    acc.employee_count_l3 = None
    acc.total_assets_l3 = None
    db.commit()
    return acc


def _make_general_pending(db):
    """独立账本的一般纳税人 + 待核：身份基线本身是一般纳税人，
    月结 VAT 走总账 222101/222102 台账，可验证闸门先于转出凭证。"""
    ensure_default_account(db, account_id=2, name="一般纳税人待核", code="test-ga",
                           taxpayer_type="general")
    acc = db.query(models.Account).filter(models.Account.id == 2).one()
    acc.employee_count_l3 = None
    acc.total_assets_l3 = None
    db.commit()
    return acc


def _ledger(db, code="test"):
    return db.query(Ledger).filter(Ledger.code == code).one()


def _seed_profit(db, revenue, cost, ledger_code="test", day=datetime(2026, 6, 20)):
    """直写收入/成本凭证布置累计利润（绕过业务引擎，仅用于布置场景）。"""
    post_manual_move(db, _ledger(db, ledger_code).id, [
        ("1122", Decimal(revenue), Decimal("0")),
        ("6001", Decimal("0"), Decimal(revenue)),
    ], day)
    post_manual_move(db, _ledger(db, ledger_code).id, [
        ("6401", Decimal(cost), Decimal("0")),
        ("1405", Decimal("0"), Decimal(cost)),
    ], day)


def _seed_vat_output(db, ledger_code="test-ga", amount="100.00"):
    """直写 222101 销项税额贷方，制造一般纳税人月结的转出未交增值税来源。"""
    post_manual_move(db, _ledger(db, ledger_code).id, [
        ("222101", Decimal("0"), Decimal(amount)),
    ], datetime(2026, 6, 20))


def _accrue_income_tax(db, amount, account_id=1):
    """直写一笔所得税计提凭证（借 6801 / 贷 222105），抬高已计提净额。"""
    from finance_integration import post_journal
    post_journal(db, account_id, EntityType.TAX_INCOME.value, {
        "amount": Decimal(amount),
        "date": CLOSE_DT,
        "source_model": EntityType.TAX_INCOME.value,
        "source_id": period_hash(PERIOD, "income"),
    })
    db.commit()


def _move_count(db) -> int:
    return db.query(AccountMove).count()


def _posted_move_types(db) -> set:
    return {row for row, in db.query(AccountMove.source_type).all()}


def _moves_of_type(db, source_type: str) -> int:
    return db.query(AccountMove).filter(
        AccountMove.source_type == source_type).count()


def _posted_222105_credit(db, ledger_code="test") -> Decimal:
    rows = (
        db.query(AccountMoveLine)
        .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .join(Ledger, LedgerAccount.ledger_id == Ledger.id)
        .filter(Ledger.code == ledger_code, LedgerAccount.code == INCOME_TAX_PAYABLE)
        .all()
    )
    return sum((line.credit_l2 or Decimal("0") for line in rows), Decimal("0"))


class TestEngineGateBlocksAccrual:
    """引擎第一道闸：待核 + delta>0 → execute 失败，任何凭证（含 VAT 转出）都不发生。"""

    def test_pending_positive_delta_blocks_before_any_voucher(self, db):
        _make_general_pending(db)
        _seed_vat_output(db)
        _seed_profit(db, "40000", "4000", ledger_code="test-ga")
        moves_before = _move_count(db)

        from engine_tax import TaxAccrualEngine
        with pytest.raises(BusinessError) as exc:
            TaxAccrualEngine(db).execute(2, PERIOD, is_prior_year=False)

        assert exc.value.code == GATE_CODE
        assert exc.value.action.value == "user_input"
        assert exc.value.data["period"] == PERIOD
        assert exc.value.data["missing_fields"] == ["从业人数", "资产总额"]
        assert exc.value.data["delta_l2"] == "9000.00"
        assert "账本设置" in exc.value.data["supplement_entry"]
        assert "STOP_RETRYING" in exc.value.ai_instruction
        assert "绕过" in exc.value.ai_instruction
        db.expire_all()
        assert _move_count(db) == moves_before, "失败事务无副作用（回归#3）"
        assert _posted_move_types(db) & set(BLOCKED_SOURCE_TYPES) == set()


class TestEngineGateBlocksReversal:
    """待核 + delta<0（冲回方向）→ 同样抛错：冲回的目标也未经资格核实。"""

    def test_pending_negative_delta_blocks_reversal(self, db):
        _make_pending(db)
        _seed_profit(db, "2000", "0")           # 利润 2000 → 25% 参考值 500
        _accrue_income_tax(db, "1000")          # 已计提 1000 → delta = -500
        moves_before = _move_count(db)

        from engine_tax import TaxAccrualEngine
        with pytest.raises(BusinessError) as exc:
            TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=False)

        assert exc.value.code == GATE_CODE
        assert exc.value.data["delta_l2"] == "-500.00"
        db.expire_all()
        assert _move_count(db) == moves_before
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value) == 0


class TestEngineGateBlocksPriorYear:
    """以前年度补提路径（is_prior_year=True）待核 → 抛错，不写 6901/3004。"""

    def test_pending_prior_year_blocks(self, db):
        _make_pending(db)
        _seed_profit(db, "40000", "4000")
        moves_before = _move_count(db)

        from engine_tax import TaxAccrualEngine
        with pytest.raises(BusinessError) as exc:
            TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=True)

        assert exc.value.code == GATE_CODE
        db.expire_all()
        assert _move_count(db) == moves_before
        assert _posted_move_types(db) & set(BLOCKED_SOURCE_TYPES) == set()


class TestMonthEndGateBeforeDepreciation:
    """月结第二道闸：待核 + 有税 → 抛错且 batch_depreciate 未被调用（闸在折旧之前）。"""

    def test_month_end_blocks_before_depreciation(self, db, monkeypatch):
        _make_pending(db)
        _seed_profit(db, "40000", "4000")
        moves_before = _move_count(db)

        from finance_orchestrator import FinanceOrchestrator
        calls = []
        original = FinanceOrchestrator.batch_depreciate

        def spy(self, period):
            calls.append(period)
            return original(self, period)

        monkeypatch.setattr(FinanceOrchestrator, "batch_depreciate", spy)

        with pytest.raises(BusinessError) as exc:
            dispatch(MonthEndClose(account_id=1, operator="test", period=PERIOD,
                                   force=False, require_confirm=False), db)

        assert exc.value.code == GATE_CODE
        assert calls == [], "资格闸必须先于折旧/摊销（P0-1：先于一切凭证）"
        db.expire_all()
        assert _move_count(db) == moves_before
        assert _posted_move_types(db) & set(BLOCKED_SOURCE_TYPES) == set()
        assert _moves_of_type(db, EntityType.DEPRECIATION.value) == 0
        assert _moves_of_type(db, EntityType.PERIOD_CLOSE.value) == 0


class TestMonthEndHttpGateError:
    """月结 HTTP 契约：409 + 结构化错误（所属期/缺失字段/补充入口），无任何写库。"""

    def test_month_end_http_returns_structured_gate_error(self, client, db):
        _make_pending(db)
        _seed_profit(db, "40000", "4000")
        moves_before = _move_count(db)

        response = client.post('/api/finance/month-close',
                               json={'period': PERIOD, 'require_confirm': False},
                               headers=make_headers())

        assert response.status_code == 409, response.text
        body = response.json()
        assert body['ok'] is False
        error = body['entity']['error']
        assert error['code'] == GATE_CODE.value
        assert error['action'] == 'user_input'
        assert error['data']['period'] == PERIOD
        assert error['data']['missing_fields'] == ["从业人数", "资产总额"]
        assert '账本设置' in error['data']['supplement_entry']
        assert 'STOP_RETRYING' in error['ai_instruction']
        db.expire_all()
        assert _move_count(db) == moves_before
        assert _posted_move_types(db) & set(BLOCKED_SOURCE_TYPES) == set()


class TestMonthEndPendingZeroDeltaPasses:
    """待核 + delta==0（已计提恰等参考值）→ 月结放行并完成损益结转，仍回显待核。"""

    def test_zero_delta_month_end_completes_with_unconfirmed_flag(self, client, db):
        _make_pending(db)
        _seed_profit(db, "4000", "0")           # 利润 4000 → 25% 参考值 1000
        _accrue_income_tax(db, "1000")          # 已计提 1000 → delta = 0

        response = client.post('/api/finance/month-close',
                               json={'period': PERIOD, 'require_confirm': False},
                               headers={**make_headers(), 'X-Operator': 'user'})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body['status'] == 'ok'
        assert body['income_tax_unconfirmed'] is True
        # 损益结转完成：本属期存在 period_close 凭证
        period_start = datetime(2026, 6, 1)
        close_move = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
            AccountMove.date_l1 >= period_start,
            AccountMove.date_l1 <= CLOSE_DT,
        ).first()
        assert close_move is not None, "delta==0 放行时损益结转必须照常完成"
        # 无新增计提凭证：除场景布置的 1 笔外，引擎不再补提
        assert _moves_of_type(db, EntityType.TAX_INCOME.value) == 1


class TestQualifiedSmallMicroAccrual:
    """资格齐备且合规 → 5% 优惠计提正确（回归#1）。"""

    def test_qualified_small_micro_accrues_at_5_percent(self, db):
        ensure_default_account(db, account_id=1)   # 默认 10 人 / 100 万资产
        _seed_profit(db, "40000", "4000")          # 利润 36000 → 36000×25%×20% = 1800

        from engine_tax import TaxAccrualEngine
        result = TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=False)

        assert result['status'] == 'ok'
        assert result['target_income_tax'] == 1800.0
        assert result['income_tax_unconfirmed'] is False
        assert _posted_222105_credit(db) == Decimal("1800.00")


class TestDisqualifiedAccrualAt25Percent:
    """人数>300 → 明确不符合优惠，按 25% 正常计提放行（回归#2/GT-D10）。"""

    def test_over_300_employees_accrues_at_25_percent_not_pending(self, db):
        acc = ensure_default_account(db, account_id=1)
        acc.employee_count_l3 = 301
        db.commit()
        _seed_profit(db, "40000", "4000")          # 利润 36000 → 25% = 9000

        from engine_tax import TaxAccrualEngine
        result = TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=False)

        assert result['status'] == 'ok'
        assert result['target_income_tax'] == 9000.0
        assert result['income_tax_unconfirmed'] is False
        assert _posted_222105_credit(db) == Decimal("9000.00")


class TestCascadeFixGate:
    """附加税级联修正（_cascade_fix）：待核 → 抛错回滚，不自动过账（拍板口径）。"""

    def test_cascade_fix_blocks_when_pending(self, db):
        from commands.tax_declaration_commands import _cascade_fix
        _make_pending(db)
        _seed_profit(db, "40000", "4000")
        _accrue_income_tax(db, "1000")          # 有计提凭证 → income_exists 命中
        moves_before = _move_count(db)

        with pytest.raises(BusinessError) as exc:
            _cascade_fix(db, 1, PERIOD)

        assert exc.value.code == GATE_CODE
        db.expire_all()
        assert _move_count(db) == moves_before
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value) == 0
        assert _moves_of_type(db, EntityType.PERIOD_CLOSE.value) == 0
