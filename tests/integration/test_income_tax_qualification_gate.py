"""P0-1 所得税资格待核闸门 + P0-2 资格接线 — 资格待核时计提/冲回不得自动入账。

判据（GT-D10 + 拍板口径）：
- 待核（属期无资格事实行/事实待核）且测算差额非零 → 计提与冲回两个方向都阻断；
  以前年度补提（is_prior_year=True）同样阻断；附加税只记自身业务，显式月结继续守同闸。
- 待核且差额为 0（已计提额恰等参考值）→ 月结放行并完成损益结转，
  结果仍回显 income_tax_unconfirmed=True。
- 明确不符合（资格事实行核实为 disqualified）→ 25% 正常口径计提放行，不算待核（GT-D10）。
- 失败事务无副作用：无 TAX_INCOME / VAT_TRANSFER_OUT / VAT_EXEMPTION 新凭证（回归#3）；
  月结的闸在 batch_depreciate 之前（先于一切凭证，P0-1 两道闸分别覆盖）。
- P0-2 接线：资格真相是属期资格事实（resolve_qualification），月结按属期取口径
  （12 月→annual，其余→季度预缴）；Account.employee_count_l3/total_assets_l3
  不再参与判定，待核场景以清空资格事实种值。

注意：integration conftest 的库重置是类级（每个类独立 DB），场景之间不得共享
布置数据——每个用例自成一个类，避免利润叠加导致断言失真。
"""
from datetime import date, datetime
from test_support.period_source import explicit_test_period_id
from decimal import Decimal

import pytest

import models
from account_codes import INCOME_TAX_PAYABLE
from commands.base import dispatch
from commands.month_end import MonthEndClose
from errors import BusinessError, ErrorCode
from helpers import make_headers, field
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from tests.factories import (
    clear_qualification_facts,
    ensure_default_account,
    seed_qualification_fact,
)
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
    """清空属期资格事实 → 小微资格待核（P0-2：缺事实行即待核，不拿 Account 值顶数）。"""
    ensure_default_account(db, account_id=account_id)
    clear_qualification_facts(db, account_id)
    return db.query(models.Account).filter(models.Account.id == account_id).one()


def _make_general_pending(db):
    """独立账本的一般纳税人 + 待核：身份基线本身是一般纳税人，
    月结 VAT 走总账 222101/222102 台账，可验证闸门先于转出凭证。"""
    ensure_default_account(db, account_id=2, name="一般纳税人待核", code="test-ga",
                           taxpayer_type="general")
    clear_qualification_facts(db, 2)
    return db.query(models.Account).filter(models.Account.id == 2).one()


def _seed_only(db, account_id, **kwargs):
    """清掉默认资格事实后只种一行（口径用例需要「该账本只有这一行」）。"""
    clear_qualification_facts(db, account_id)
    return seed_qualification_fact(db, account_id, **kwargs)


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
        "account_period_id": explicit_test_period_id(db, account_id, PERIOD),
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
            TaxAccrualEngine(db).execute(2, PERIOD, is_prior_year=False, account_period_id=explicit_test_period_id(db, 2, PERIOD))

        assert exc.value.code == GATE_CODE
        assert exc.value.action.value == "user_input"
        assert exc.value.data["period"] == PERIOD
        assert exc.value.data["missing_fields"] == ["从业人数", "资产总额", "行业限制判定"]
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
            TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, PERIOD))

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
            TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, PERIOD))

        assert exc.value.code == GATE_CODE
        db.expire_all()
        assert _move_count(db) == moves_before
        assert _posted_move_types(db) & set(BLOCKED_SOURCE_TYPES) == set()


class TestMonthEndGateBeforeDepreciation:
    """月结第二道闸：待核 + 有税 → 抛错且实际月结处理器未被调用（闸在折旧之前）。"""

    def test_month_end_blocks_before_depreciation(self, db, monkeypatch):
        _make_pending(db)
        _seed_profit(db, "40000", "4000")
        moves_before = _move_count(db)

        from commands.month_end import MonthEndCloseHandler
        calls = []
        original = MonthEndCloseHandler.handle

        def spy(self, cmd, session):
            calls.append(cmd.period)
            return original(self, cmd, session)

        # The actual parent handler owns every accrual/close child now;
        # observe entry even on a ledger with no depreciable assets.
        monkeypatch.setattr(MonthEndCloseHandler, "handle", spy)

        from test_support.command_session import signed_in
        with signed_in(db, 1), pytest.raises(BusinessError) as exc:
            dispatch(MonthEndClose(account_id=1, operator="user", period=PERIOD,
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
        # 前端身份拿到原样响应（没有 ok 外壳）；判据看错误码与动作
        error = field(body, "error")
        assert error['code'] == GATE_CODE.value
        assert error['action'] == 'user_input'
        assert error['data']['period'] == PERIOD
        assert error['data']['missing_fields'] == ["从业人数", "资产总额", "行业限制判定"]
        assert '账本设置' in error['data']['supplement_entry']
        assert 'STOP_RETRYING' in error['ai_instruction']
        db.expire_all()
        assert _move_count(db) == moves_before
        assert _posted_move_types(db) & set(BLOCKED_SOURCE_TYPES) == set()


class TestMonthEndPendingZeroDeltaPasses:
    """待核 + delta==0（已计提恰等参考值）→ 月结放行并完成损益结转，仍回显待核。"""

    def test_zero_delta_month_end_completes_with_unconfirmed_flag(self, client, db):
        _make_pending(db)
        # Formal close needs actual receivable originals. The same 4,000
        # revenue comes from a real authorized service invoice, not a bare 1122 row.
        from tests.integration.test_income_tax_correction_flow import _seed_profit as seed_real_profit
        sale_id = seed_real_profit(db, client, datetime(2026, 6, 20), revenue="4000")
        assert sale_id is not None and db.get(models.SaleOrder, sale_id).total_price_l1 == Decimal("4000")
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
    """属期资格事实齐备且核实符合 → 5% 优惠计提正确（回归#1，P0-2 接线）。"""

    def test_qualified_small_micro_accrues_at_5_percent(self, db):
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="prepayment", year=2026, quarter=2)
        _seed_profit(db, "40000", "4000")          # 利润 36000 → 36000×25%×20% = 1800

        from engine_tax import TaxAccrualEngine
        result = TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, PERIOD))

        assert result['status'] == 'ok'
        assert result['target_income_tax'] == 1800.0
        assert result['income_tax_unconfirmed'] is False
        assert _posted_222105_credit(db) == Decimal("1800.00")


class TestDisqualifiedAccrualAt25Percent:
    """资格事实核实为不符合 → 25% 正常计提放行，不算待核（回归#2/GT-D10）。"""

    def test_disqualified_fact_accrues_at_25_percent_not_pending(self, db):
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="prepayment", year=2026, quarter=2,
                   employee_count=301, verify_status="disqualified",
                   verify_note="人工核实：从业人数超限")
        _seed_profit(db, "40000", "4000")          # 利润 36000 → 25% = 9000

        from engine_tax import TaxAccrualEngine
        result = TaxAccrualEngine(db).execute(1, PERIOD, is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, PERIOD))

        assert result['status'] == 'ok'
        assert result['target_income_tax'] == 9000.0
        assert result['income_tax_unconfirmed'] is False
        assert _posted_222105_credit(db) == Decimal("9000.00")


class TestDecemberCloseReadsAnnualFacts:
    """P0-2 口径接线：2025-12 月结走 annual 口径（12 月→annual）。"""

    def test_december_close_reads_annual_facts(self, db):
        """只有 annual/2025 事实行（无 2025 Q4 预缴行）→ 12 月月结仍 5% 优惠。"""
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="annual", year=2025, quarter=None)
        _seed_profit(db, "40000", "4000", day=datetime(2025, 6, 20))

        from engine_tax import TaxAccrualEngine
        result = TaxAccrualEngine(db).execute(1, "2025-12", is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, "2025-12"))

        assert result['status'] == 'ok'
        assert result['target_income_tax'] == 1800.0
        assert result['income_tax_unconfirmed'] is False


class TestPrepaymentPeriodDoesNotBorrowAnnualFacts:
    """P0-2 口径接线：预缴属期只认 prepayment 行，annual 行不顶数（口径不符不跨用）。"""

    def test_prepayment_period_does_not_borrow_annual_facts(self, db):
        """2026-06 属期走 prepayment/Q2：只有 annual/2026 行 → 待核。"""
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="annual", year=2026, quarter=None)
        _seed_profit(db, "40000", "4000")

        from engine_income_tax import IncomeTaxEngine
        r = IncomeTaxEngine(db).calculate(1, PERIOD)

        assert r.qualification_status == "pending_review"
        assert r.small_micro_unconfirmed is True
        assert r.postable is False
        assert any("口径不符不跨用" in note for note in r.qualification_conflict_notes)


class TestQ2PrepaymentFactsQualifyJuneClose:
    """P0-2 口径接线：2026-06 属期走 prepayment/Q2，该口径事实行齐 → 5%。"""

    def test_q2_prepayment_facts_qualify_june_close(self, db):
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="prepayment", year=2026, quarter=2)
        _seed_profit(db, "40000", "4000")

        from engine_income_tax import IncomeTaxEngine
        r = IncomeTaxEngine(db).calculate(1, PERIOD)

        assert r.qualification_status == "qualified"
        assert r.small_micro_unconfirmed is False
        assert r.tax_rate_l2 == Decimal("0.25")   # 回显法定税率，税额走 5% 公式
        assert r.tax_payable_l2 == Decimal("1800.00")   # 36000 × 25% × 20%


class _DeclarationPathBase:
    """P0-2 申报路径接线基座：利润表取数 + 预缴表调用。

    每个用例自成一个类（类级库共享，避免利润叠加断言失真）。
    """

    def _seed_q_income(self, db, year, quarter, revenue="100000", cost="10000"):
        """直写某季度收入/成本凭证（A200000 取数走利润表）。"""
        from crud.finance.tax_declarations import _quarter_range
        start, end_exclusive = _quarter_range(year, quarter)
        day = start + (end_exclusive - start) / 2
        post_manual_move(db, _ledger(db).id, [
            ("1122", Decimal(revenue), Decimal("0")),
            ("6001", Decimal("0"), Decimal(revenue)),
        ], day)
        post_manual_move(db, _ledger(db).id, [
            ("6401", Decimal(cost), Decimal("0")),
            ("1405", Decimal("0"), Decimal(cost)),
        ], day)

    def _result(self, db, **kwargs):
        from crud.finance.tax_declarations import generate_income_tax_prepayment
        return generate_income_tax_prepayment(db, 1, **kwargs)


class TestAnnualDeclarationReadsAnnualFacts(_DeclarationPathBase):
    """年度属期（quarter=None）→ annual 口径：annual/2025 事实行 → 5% 优惠。"""

    def test_annual_declaration_reads_annual_facts(self, db):
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="annual", year=2025, quarter=None)
        self._seed_q_income(db, 2025, 2)           # 全年利润 90000

        result = self._result(db, year=2025, quarter=None)

        # 90000 × 25% × 20% = 4500；减免 = 法定 22500 − 4500 = 18000
        assert result["income_type"] == "small_micro"
        assert result["actual_tax_payable"] == Decimal("4500.00")
        assert result["small_micro_discount"] == Decimal("18000.00")
        assert result["small_micro_unconfirmed"] is False


class TestQuarterDeclarationReadsPrepaymentFacts(_DeclarationPathBase):
    """季度属期 → prepayment 口径：读本季度预缴事实行，不误读 annual。

    Q1 与 Q4 各跑一次：Q4 的预缴期末是 12-31，与年度口径同一天，
    最容易被误读成 annual；只种 Q4 预缴行时若误读 annual 会因无行转待核
    （25% 参考值 22500），断言会红。所以 Q4 那一格必须保留。
    """

    @pytest.mark.parametrize("quarter", [
        pytest.param(1, id="Q1"),
        pytest.param(4, id="Q4-不得误读annual"),
    ])
    def test_quarter_declaration_reads_prepayment_facts(self, db, quarter):
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="prepayment", year=2026, quarter=quarter)
        self._seed_q_income(db, 2026, quarter)

        result = self._result(db, year=2026, quarter=quarter)

        assert result["income_type"] == "small_micro"
        assert result["actual_tax_payable"] == Decimal("4500.00")
        assert result["small_micro_unconfirmed"] is False


class TestQuarterDeclarationWithoutFactsIsPending(_DeclarationPathBase):
    """季度属期无事实行 → 待核：25% 参考值 + unconfirmed 标记（不拿 annual 行顶数）。"""

    def test_quarter_declaration_without_facts_is_pending(self, db):
        ensure_default_account(db, account_id=1)
        _seed_only(db, 1, caliber="annual", year=2026, quarter=None)
        self._seed_q_income(db, 2026, 1)

        result = self._result(db, year=2026, quarter=1)

        # 利润 90000 ≤ 300 万 → 待核参考值 25% = 22500
        assert result["small_micro_unconfirmed"] is True
        assert result["actual_tax_payable"] == Decimal("22500.00")
        assert "从业人数" in result["small_micro_missing"]


class TestExplicitCloseAfterSurchargeGate:
    """Open-period surcharge must not run income-tax accrual before explicit close."""

    def test_surcharge_does_not_bypass_pending_qualification_at_explicit_close(self, client, db):
        _make_pending(db)
        _seed_profit(db, "40000", "4000")
        _accrue_income_tax(db, "1000")
        vat = client.post('/api/tax/declare', headers=make_headers('user'), json={'period':'2026-Q2','taxpayer_type':'small_scale'})
        assert vat.status_code == 200, vat.text
        surcharge = client.post('/api/tax/surcharge-declaration', headers=make_headers('user'), json={
            'period':'2026-Q2','urban_construction_tax_l1':'7','education_surcharge_l1':'3','local_education_surcharge_l1':'2'})
        assert surcharge.status_code == 200, surcharge.text
        db.expire_all()
        assert _moves_of_type(db, EntityType.TAX_INCOME.value) == 1
        assert _moves_of_type(db, EntityType.TAX_SURCHARGE.value) == 1
        before = _move_count(db)
        response = client.post('/api/finance/month-close', headers=make_headers('user'), json={'period': PERIOD,'require_confirm':True})
        assert response.status_code == 409 and response.json()['error']['code'] == GATE_CODE.value, response.text
        assert response.json()['error']['data']['delta_l2'] == '7997.00'
        db.expire_all()
        assert _move_count(db) == before
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value) == 0
        assert _moves_of_type(db, EntityType.PERIOD_CLOSE.value) == 0
