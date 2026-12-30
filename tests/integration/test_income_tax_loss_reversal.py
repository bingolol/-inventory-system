"""累计亏损月份必须冲回旧计提 — 目标税额为 0 也是合法的冲回目标。

判据（方案 A+B 的验收点）：
- 资格已核实、累计亏损（目标 0）、已有计提 → 月结按既有冲回路径生成差额凭证，
  该属期累计已计提净额归 0，只读预检 delta 归 0；
- 累计利润恰为 0（目标 0）同样冲回；
- 重复执行不叠加税务调整（同状态 delta 归零不进计提分支）；
- 资格待核 + 有待冲回额 → 原资格闸门阻断，凭证/结转/余额无任何新增；
- 资格待核 + 累计亏损（目标 0）→ 月结放行完成结转，但仍回显待核，且不新增计提；
- 恢复盈利后按正确累计目标补提，方向不因上月冲回而反；
- 跨年：以前年度补提路径同样按差额（含冲回）执行，仍走 6901/3004。

布置口径：利润/已计提凭证是场景输入（直写布置，金额取引擎算出的目标值，
不硬编码）；税额断言一律取引擎/命令算出的目标值。
"""
from datetime import datetime
from decimal import Decimal

import pytest

from commands.base import dispatch
from commands.month_end import MonthEndClose
from commands.month_end_preview import preview_month_close
from engine_income_tax import IncomeTaxEngine
from errors import BusinessError, ErrorCode
from finance_integration import post_journal
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from tests.factories import clear_qualification_facts, ensure_default_account
from tests.unit.test_engine_period_close import post_manual_move

INCOME_TAX_PAYABLE = "222105"
INCOME_TAX_EXPENSE = "6801"
TAX_FAMILY_SOURCE_TYPES = (
    EntityType.TAX_INCOME.value,
    EntityType.TAX_INCOME_REVERSAL.value,
    EntityType.TAX_INCOME_PRIOR_YEAR.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL.value,
)


# ───────────────────────────── 布置与读取助手 ─────────────────────────────


def _ledger(db, code="test"):
    return db.query(Ledger).filter(Ledger.code == code).one()


def _seed_profit(db, day, revenue="0", cost="0"):
    """直写收入/成本凭证布置利润（绕过业务引擎，仅用于布置场景）。"""
    ledger = _ledger(db)
    if Decimal(revenue) != 0:
        post_manual_move(db, ledger.id, [
            ("1122", Decimal(revenue), Decimal("0")),
            ("6001", Decimal("0"), Decimal(revenue)),
        ], day)
    if Decimal(cost) != 0:
        # 贷记 2241 其他应付款而不是 1405 存货：月结放行核对会把「总账存货
        # 与库存独立重算不一致」列为已证实差异并阻断，测试夹具本身不制造错账。
        post_manual_move(db, ledger.id, [
            ("6401", Decimal(cost), Decimal("0")),
            ("2241", Decimal("0"), Decimal(cost)),
        ], day)


def _seed_tax_move(db, period, reverse, amount, tag="seed"):
    """直写一笔历史所得税计提/冲回凭证（模拟旧系统/人工入账身份）。"""
    from utils.period import parse_period, period_hash
    _, close_dt = parse_period(period)
    move_type = (EntityType.TAX_INCOME_REVERSAL.value if reverse
                 else EntityType.TAX_INCOME.value)
    move = post_journal(db, 1, move_type, {
        "amount": Decimal(amount),
        "date": close_dt,
        "source_model": move_type,
        "source_id": period_hash(period, tag),
    })
    db.commit()
    return move


def _calc(db, period):
    return IncomeTaxEngine(db).calculate(1, period)


def _line_net(db, code, start=None, end=None, exclude_source_types=()):
    """科目（精确码）在 [start, end] 的贷−借净额。"""
    query = (
        db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .join(AccountMove, AccountMoveLine.move_id == AccountMove.id)
        .filter(LedgerAccount.ledger_id == _ledger(db).id,
                LedgerAccount.code == code)
    )
    if start is not None:
        query = query.filter(AccountMove.date_l1 >= start)
    if end is not None:
        query = query.filter(AccountMove.date_l1 <= end)
    if exclude_source_types:
        query = query.filter(
            AccountMove.source_type.notin_(list(exclude_source_types)))
    total = Decimal("0")
    for debit, credit in query.all():
        total += Decimal(str(credit or 0)) - Decimal(str(debit or 0))
    return total


def _close(db, period, force=False):
    result = dispatch(MonthEndClose(account_id=1, operator="user", period=period,
                                    force=force, require_confirm=False), db)
    db.commit()
    db.expire_all()
    return result


def _preview(db, period):
    return preview_month_close(db, 1, period)


def _tax_family_ids(db):
    return {m.id for m in db.query(AccountMove).filter(
        AccountMove.source_type.in_(TAX_FAMILY_SOURCE_TYPES),
        AccountMove.is_reversal == False,  # noqa: E712
    ).all()}


def _moves_of_type(db, source_type):
    return db.query(AccountMove).filter(
        AccountMove.ledger_id == _ledger(db).id,
        AccountMove.source_type == source_type,
        AccountMove.is_reversal == False,  # noqa: E712
    ).all()


def _make_pending_account(db):
    """资格待核态：清空默认资格事实（缺行即待核）。"""
    acc = ensure_default_account(db, account_id=1)
    clear_qualification_facts(db)
    return acc


# ─────────────────────── 主路径：亏损月份冲回旧计提 ───────────────────────


class TestLossMonthReversesAccrual:
    """累计亏损（目标 0）→ 按既有冲回路径冲回，累计计提与预检差额归 0。"""

    def test_loss_month_reverses_prior_accrual_and_preview_converges(self, db):
        ensure_default_account(db, account_id=1)

        # 1 月盈利 → 已核实资格下按 5% 口径计提（金额取引擎算出的目标值）
        _seed_profit(db, datetime(2026, 1, 20), revenue="4000")
        r_jan = _calc(db, "2026-01")
        assert r_jan.qualification_status == "qualified"
        assert r_jan.tax_payable_l2 > 0
        assert _close(db, "2026-01")["status"] == "ok"
        posted_jan = _calc(db, "2026-01").posted_l2
        assert posted_jan == r_jan.tax_payable_l2

        # 2 月大额成本 → 累计亏损：目标 0，已计提仍为上月数
        _seed_profit(db, datetime(2026, 2, 20), cost=str(posted_jan * 200))
        r_before = _calc(db, "2026-02")
        assert r_before.profit_l2 < 0, "场景自检：累计必须是亏损"
        assert r_before.tax_payable_l2 == Decimal("0"), "亏损目标税额必须为 0"
        assert r_before.posted_l2 == posted_jan
        assert r_before.delta_l2 == -posted_jan, "场景自检：存在待冲回差额"
        assert r_before.postable is True, "资格已核实 → 冲回可过账"

        result = _close(db, "2026-02")

        assert result["status"] == "ok"
        assert Decimal(str(result["target_income_tax"])) == Decimal("0")
        # 引擎复算：累计已计提净额归 0，差额归 0
        r_after = _calc(db, "2026-02")
        assert r_after.posted_l2 == Decimal("0"), "亏损月份必须冲回旧计提"
        assert r_after.delta_l2 == Decimal("0")

        # 冲回走既有 TAX_INCOME_REVERSAL 路径，金额 = 原计提额，记属期日期
        reversals = _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value)
        assert len(reversals) == 1
        assert Decimal(str(reversals[0].amount_total_l2)) == posted_jan
        assert str(reversals[0].date_l1)[:10] == "2026-02-28"
        assert reversals[0].source_id is not None, "调整来源必须可回查"
        # 原计提凭证保留（不删除、不改写）
        accruals = _moves_of_type(db, EntityType.TAX_INCOME.value)
        assert len(accruals) == 1
        assert Decimal(str(accruals[0].amount_total_l2)) == posted_jan

        # 只读预检：目标 0 / 已计提 0 / 差额 0
        preview = _preview(db, "2026-02")
        projected = preview["projected_income_tax"]
        assert Decimal(str(projected["target"])) == Decimal("0")
        assert Decimal(str(projected["posted"])) == Decimal("0")
        assert Decimal(str(projected["delta"])) == Decimal("0")
        assert preview["can_close"] is True

class TestZeroCumulativeProfitReverses:
    """累计利润恰为 0（目标 0，不是负数）→ 同样冲回。"""

    def test_zero_cumulative_profit_also_reverses(self, db):
        """累计利润恰为 0（不是负数）→ 目标同样为 0，仍须冲回。"""
        ensure_default_account(db, account_id=1)

        _seed_profit(db, datetime(2026, 1, 20), revenue="4000")
        assert _close(db, "2026-01")["status"] == "ok"
        posted_jan = _calc(db, "2026-01").posted_l2
        assert posted_jan > 0

        # 2 月等额成本把累计利润压到恰好 0
        _seed_profit(db, datetime(2026, 2, 20), cost="4000")
        r_before = _calc(db, "2026-02")
        assert r_before.profit_l2 == Decimal("0")
        assert r_before.tax_payable_l2 == Decimal("0")
        assert r_before.delta_l2 == -posted_jan

        assert _close(db, "2026-02")["status"] == "ok"

        r_after = _calc(db, "2026-02")
        assert r_after.posted_l2 == Decimal("0")
        assert r_after.delta_l2 == Decimal("0")
        assert _preview(db, "2026-02")["projected_income_tax"]["delta"] == 0.0

class TestRepeatCloseDoesNotDuplicate:
    """重复月结：delta 归零后不再生成税务调整。"""

    def test_repeat_close_does_not_duplicate_reversal(self, db):
        """重复月结：delta 归零后不再生成税务调整，凭证集合不变。"""
        ensure_default_account(db, account_id=1)

        _seed_profit(db, datetime(2026, 1, 20), revenue="4000")
        assert _close(db, "2026-01")["status"] == "ok"
        _seed_profit(db, datetime(2026, 2, 20), cost="800000")
        assert _calc(db, "2026-02").delta_l2 < 0
        assert _close(db, "2026-02")["status"] == "ok"

        tax_before = _tax_family_ids(db)
        net_before = _line_net(db, INCOME_TAX_PAYABLE)
        preview_before = _preview(db, "2026-02")["projected_income_tax"]

        # 重复普通月结与重复 force 重算都不得叠加税务调整
        for force in (False, True):
            assert _close(db, "2026-02", force=force)["status"] == "ok"
            assert _tax_family_ids(db) == tax_before, f"force={force} 新增了税务凭证"
            assert _line_net(db, INCOME_TAX_PAYABLE) == net_before
            assert _calc(db, "2026-02").delta_l2 == Decimal("0")
        assert _preview(db, "2026-02")["projected_income_tax"] == preview_before

class TestRecoveryToProfitAccruesAgain:
    """冲回后恢复盈利：按正确累计目标补提，方向不反。"""

    def test_recovery_to_profit_accrues_again_in_right_direction(self, db):
        """冲回后恢复盈利：按正确累计目标补提，方向不因上月冲回而反。"""
        ensure_default_account(db, account_id=1)

        _seed_profit(db, datetime(2026, 1, 20), revenue="4000")
        assert _close(db, "2026-01")["status"] == "ok"
        _seed_profit(db, datetime(2026, 2, 20), cost="800000")
        assert _close(db, "2026-02")["status"] == "ok"
        assert _calc(db, "2026-02").posted_l2 == Decimal("0")

        # 3 月重新盈利（累计转正）
        _seed_profit(db, datetime(2026, 3, 20), revenue="900000")
        r_mar_before = _calc(db, "2026-03")
        assert r_mar_before.profit_l2 > 0
        assert r_mar_before.delta_l2 == r_mar_before.tax_payable_l2, \
            "已计提为 0 → 补提额就是目标值"

        assert _close(db, "2026-03")["status"] == "ok"

        r_mar_after = _calc(db, "2026-03")
        assert r_mar_after.posted_l2 == r_mar_after.tax_payable_l2
        assert r_mar_after.delta_l2 == Decimal("0")
        accruals = _moves_of_type(db, EntityType.TAX_INCOME.value)
        assert len(accruals) == 2, "1 月计提 + 3 月补提"
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value)[0].amount_total_l2


# ─────────────────────── 反向防线：资格待核仍被拦截 ───────────────────────


class TestPendingQualificationStillBlocks:
    """只修 A 不能放开未核实的冲回：亏损分支必须带回待核状态。"""

    def test_pending_loss_with_reversal_delta_is_blocked_without_side_effects(self, db):
        _make_pending_account(db)
        # 历史 25% 时代计提（人工身份），本月累计亏损 → 目标 0、有待冲回额
        _seed_profit(db, datetime(2026, 3, 20), revenue="1000")
        r_pending = _calc(db, "2026-03")
        _seed_tax_move(db, "2026-03", reverse=False,
                       amount=r_pending.tax_payable_l2, tag="seed_v90")
        _seed_profit(db, datetime(2026, 3, 25), cost="5000")

        r_before = _calc(db, "2026-03")
        assert r_before.profit_l2 < 0
        assert r_before.tax_payable_l2 == Decimal("0")
        assert r_before.delta_l2 < 0, "场景自检：有待冲回额"
        assert r_before.qualification_status == "pending_review"
        assert r_before.small_micro_unconfirmed is True
        assert r_before.postable is False, "待核亏损的冲回不得被判为可过账"

        moves_before = db.query(AccountMove).count()
        tax_before = _tax_family_ids(db)
        preview_before = _preview(db, "2026-03")
        assert preview_before["can_close"] is False
        assert Decimal(str(preview_before["projected_income_tax"]["delta"])) < 0

        with pytest.raises(BusinessError) as exc:
            dispatch(MonthEndClose(account_id=1, operator="user", period="2026-03",
                                   force=False, require_confirm=False), db)
        db.rollback()

        assert exc.value.code == ErrorCode.INCOME_TAX_QUALIFICATION_PENDING
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before, "失败事务无副作用"
        assert _tax_family_ids(db) == tax_before
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value) == []
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value).count() == 0

class TestPendingLossZeroDeltaPasses:
    """待核 + 亏损 + delta==0 → 放行结转，仍回显待核。"""

    def test_pending_loss_with_zero_delta_passes_but_stays_unconfirmed(self, db):
        """待核 + 亏损 + 已计提恰为 0（delta==0）→ 放行结转，仍回显待核。"""
        _make_pending_account(db)
        _seed_profit(db, datetime(2026, 3, 20), cost="5000")

        r_before = _calc(db, "2026-03")
        assert r_before.profit_l2 < 0
        assert r_before.delta_l2 == Decimal("0")
        assert r_before.postable is True

        result = _close(db, "2026-03")

        assert result["status"] == "ok"
        assert result["income_tax_unconfirmed"] is True, "亏损分支不得丢掉待核标记"
        assert _moves_of_type(db, EntityType.TAX_INCOME.value) == []
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value) == []
        # 损益结转照常完成
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value).count() >= 1

class TestPendingLossPreviewReportsUnconfirmed:
    """预检不得把待核亏损读成「资格已确认」。"""

    def test_pending_loss_preview_reports_unconfirmed(self, db):
        """预检同样不得把待核亏损读成「资格已确认」。"""
        _make_pending_account(db)
        _seed_profit(db, datetime(2026, 3, 20), cost="5000")

        preview = _preview(db, "2026-03")

        assert preview["qualification"]["small_micro_unconfirmed"] is True
        assert preview["qualification"]["status"] == "unconfirmed"
        assert preview["qualification"]["qualification_status"] == "pending_review"
        assert preview["projected_income_tax"]["delta"] == 0
        assert preview["projected_income_tax"]["postable"] is True
        assert preview["can_close"] is True
        assert "待核" in preview["qualification"]["note"]
        assert not any(b["code"] == "INCOME_TAX_QUALIFICATION_PENDING" for b in preview["blockers"])


# ─────────────────────────── 跨年：以前年度路径同样按差额 ───────────────────────────


class TestPriorYearLossReversal:
    """以前年度补提/冲回路径（6901/3004）同样以差额决定，不要求税率大于 0。"""

    def test_prior_year_loss_reverses_accrual(self, db):
        # factories 默认已种 2025 annual 口径「已核实符合」事实（12 月月结走 annual）
        ensure_default_account(db, account_id=1)

        _seed_profit(db, datetime(2025, 6, 20), revenue="4000")
        from engine_tax import TaxAccrualEngine
        accrual = TaxAccrualEngine(db).execute(1, "2025-12", is_prior_year=False)
        assert accrual["status"] == "ok"
        posted = _calc(db, "2025-12").posted_l2
        assert posted > 0

        # 2026 年补结 2025 年 12 月：新增成本把 2025 年累计利润打到亏损
        _seed_profit(db, datetime(2025, 7, 20), cost=str(posted * 200))
        r_before = _calc(db, "2025-12")
        assert r_before.profit_l2 < 0
        assert r_before.tax_payable_l2 == Decimal("0")
        assert r_before.delta_l2 == -posted

        result = TaxAccrualEngine(db).execute(1, "2025-12", is_prior_year=True)
        db.commit()
        db.expire_all()

        assert result["status"] == "ok"
        assert result["is_prior_year"] is True
        r_after = _calc(db, "2025-12")
        assert r_after.posted_l2 == Decimal("0")
        assert r_after.delta_l2 == Decimal("0")
        # 以前年度冲回：6901 借贷等额（净额 0），3004 贷方收回原计提，不走当年 6801
        assert _line_net(db, "6901") == Decimal("0")
        assert _line_net(db, "3004") == posted
        # 以前年度冲回不得动当年 6801：该科目只有原计提那一笔（借 posted）
        expense_moves = (
            db.query(AccountMoveLine)
            .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
            .filter(LedgerAccount.ledger_id == _ledger(db).id,
                    LedgerAccount.code == INCOME_TAX_EXPENSE)
            .all()
        )
        assert len(expense_moves) == 1
        assert _line_net(db, INCOME_TAX_EXPENSE) == -posted
        prior_reversals = _moves_of_type(
            db, EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value)
        assert len(prior_reversals) == 1
        assert Decimal(str(prior_reversals[0].amount_total_l2)) == posted