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

布置口径：利润由真实认证 HTTP 服务销项/费用形成；历史已计提凭证是
合成前置事实（金额取引擎算出的目标值，不硬编码）。月结/预检走真实授权入口；
以前年度专项引擎本身没有公开写入口，单独保留低层 6901/3004 会计断言。
"""
from datetime import datetime
from test_support.period_source import explicit_test_period_id
from decimal import Decimal

from engine_income_tax import IncomeTaxEngine
from errors import ErrorCode
from helpers import make_headers
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, Ledger, LedgerAccount
from operation_result import EntityType
from tests.factories import clear_qualification_facts, ensure_default_account
from test_support.auth import ensure_test_user, test_auth_headers as auth_headers
from tests.integration.test_income_tax_correction_flow import (
    _close as _authenticated_close, _move_fingerprint, _seed_historical_tax_move, _seed_profit,
)
from tests.integration.test_month_end_shared_check_485 import _preview as _month_preview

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


def _close(db, client, period, force=False, *, expected_error=None):
    return _authenticated_close(db, client, period, force, expected_error=expected_error)


def _preview(db, client, period):
    assert not (db.new or db.dirty or db.deleted)
    db.rollback()
    result = _month_preview(client, period)
    db.expire_all()
    return result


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
    clear_qualification_facts(db, account_id=acc.id)
    return acc


# ─────────────────────── 主路径：亏损月份冲回旧计提 ───────────────────────


class TestLossMonthReversesAccrual:
    """累计亏损（目标 0）→ 按既有冲回路径冲回，累计计提与预检差额归 0。"""

    def test_loss_month_reverses_prior_accrual_and_preview_converges(self, db, client):
        ensure_default_account(db, account_id=1)

        # 1 月盈利 → 已核实资格下按 5% 口径计提（金额取引擎算出的目标值）
        _seed_profit(db, client, datetime(2026, 1, 20), revenue="4000")
        r_jan = _calc(db, "2026-01")
        assert r_jan.qualification_status == "qualified"
        assert r_jan.tax_payable_l2 > 0
        assert _close(db, client, "2026-01")["status"] == "ok"
        posted_jan = _calc(db, "2026-01").posted_l2
        assert posted_jan == r_jan.tax_payable_l2
        original = _move_fingerprint(_moves_of_type(db, EntityType.TAX_INCOME.value)[0])

        # 2 月大额成本 → 累计亏损：目标 0，已计提仍为上月数
        _seed_profit(db, client, datetime(2026, 2, 20), cost=str(posted_jan * 200))
        r_before = _calc(db, "2026-02")
        assert r_before.profit_l2 < 0, "场景自检：累计必须是亏损"
        assert r_before.tax_payable_l2 == Decimal("0"), "亏损目标税额必须为 0"
        assert r_before.posted_l2 == posted_jan
        assert r_before.delta_l2 == -posted_jan, "场景自检：存在待冲回差额"
        assert r_before.postable is True, "资格已核实 → 冲回可过账"

        result = _close(db, client, "2026-02")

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
        assert _move_fingerprint(accruals[0]) == original

        # 只读预检：目标 0 / 已计提 0 / 差额 0
        preview = _preview(db, client, "2026-02")
        projected = preview["projected_income_tax"]
        assert Decimal(str(projected["target"])) == Decimal("0")
        assert Decimal(str(projected["posted"])) == Decimal("0")
        assert Decimal(str(projected["delta"])) == Decimal("0")
        assert preview["can_close"] is True

class TestZeroCumulativeProfitReverses:
    """累计利润恰为 0（目标 0，不是负数）→ 同样冲回。"""

    def test_zero_cumulative_profit_also_reverses(self, db, client):
        """累计利润恰为 0（不是负数）→ 目标同样为 0，仍须冲回。"""
        ensure_default_account(db, account_id=1)

        _seed_profit(db, client, datetime(2026, 1, 20), revenue="4000")
        assert _close(db, client, "2026-01")["status"] == "ok"
        posted_jan = _calc(db, "2026-01").posted_l2
        assert posted_jan > 0

        # 2 月等额成本把累计利润压到恰好 0
        _seed_profit(db, client, datetime(2026, 2, 20), cost="4000")
        r_before = _calc(db, "2026-02")
        assert r_before.profit_l2 == Decimal("0")
        assert r_before.tax_payable_l2 == Decimal("0")
        assert r_before.delta_l2 == -posted_jan

        assert _close(db, client, "2026-02")["status"] == "ok"

        r_after = _calc(db, "2026-02")
        assert r_after.posted_l2 == Decimal("0")
        assert r_after.delta_l2 == Decimal("0")
        assert _preview(db, client, "2026-02")["projected_income_tax"]["delta"] == 0.0

class TestRepeatCloseDoesNotDuplicate:
    """重复月结：delta 归零后不再生成税务调整。"""

    def test_repeat_close_does_not_duplicate_reversal(self, db, client):
        """重复月结：delta 归零后不再生成税务调整，凭证集合不变。"""
        ensure_default_account(db, account_id=1)

        _seed_profit(db, client, datetime(2026, 1, 20), revenue="4000")
        assert _close(db, client, "2026-01")["status"] == "ok"
        _seed_profit(db, client, datetime(2026, 2, 20), cost="800000")
        assert _calc(db, "2026-02").delta_l2 < 0
        assert _close(db, client, "2026-02")["status"] == "ok"

        tax_before = _tax_family_ids(db)
        net_before = _line_net(db, INCOME_TAX_PAYABLE)
        preview_before = _preview(db, client, "2026-02")["projected_income_tax"]

        # 重复普通月结与重复 force 重算都不得叠加税务调整
        for force in (False, True):
            assert _close(db, client, "2026-02", force=force)["status"] == "ok"
            assert _tax_family_ids(db) == tax_before, f"force={force} 新增了税务凭证"
            assert _line_net(db, INCOME_TAX_PAYABLE) == net_before
            assert _calc(db, "2026-02").delta_l2 == Decimal("0")
        assert _preview(db, client, "2026-02")["projected_income_tax"] == preview_before

class TestRecoveryToProfitAccruesAgain:
    """冲回后恢复盈利：按正确累计目标补提，方向不反。"""

    def test_recovery_to_profit_accrues_again_in_right_direction(self, db, client):
        """冲回后恢复盈利：按正确累计目标补提，方向不因上月冲回而反。"""
        ensure_default_account(db, account_id=1)

        _seed_profit(db, client, datetime(2026, 1, 20), revenue="4000")
        assert _close(db, client, "2026-01")["status"] == "ok"
        _seed_profit(db, client, datetime(2026, 2, 20), cost="800000")
        assert _close(db, client, "2026-02")["status"] == "ok"
        assert _calc(db, "2026-02").posted_l2 == Decimal("0")

        # 3 月重新盈利（累计转正）
        _seed_profit(db, client, datetime(2026, 3, 20), revenue="900000")
        r_mar_before = _calc(db, "2026-03")
        assert r_mar_before.profit_l2 > 0
        assert r_mar_before.delta_l2 == r_mar_before.tax_payable_l2, \
            "已计提为 0 → 补提额就是目标值"

        assert _close(db, client, "2026-03")["status"] == "ok"

        r_mar_after = _calc(db, "2026-03")
        assert r_mar_after.posted_l2 == r_mar_after.tax_payable_l2
        assert r_mar_after.delta_l2 == Decimal("0")
        accruals = _moves_of_type(db, EntityType.TAX_INCOME.value)
        assert len(accruals) == 2, "1 月计提 + 3 月补提"
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value)[0].amount_total_l2


# ─────────────────────── 反向防线：资格待核仍被拦截 ───────────────────────


class TestPendingQualificationStillBlocks:
    """只修 A 不能放开未核实的冲回：亏损分支必须带回待核状态。"""

    def test_pending_loss_with_reversal_delta_is_blocked_without_side_effects(self, db, client):
        _make_pending_account(db)
        # 独立账套、仅有本账套成员权限的实际令牌；不能通过伪造账套头跨账月结。
        other = ensure_default_account(db, account_id=2, name="独立亏损冲回对照账", code="loss_other")
        member = ensure_test_user(db, account_id=1, username="loss-scope-member", role="user")
        token = auth_headers(db=db, username=member.username)
        wrong_headers = {**make_headers(account_id=other.id), **token}
        period_count = db.query(AccountPeriod).count()
        original_moves = {_move_fingerprint(m) for m in db.query(AccountMove).all()}
        for response in (
            client.get("/api/finance/month-close/preview", params={"period": "2026-03"}, headers=wrong_headers),
            client.post("/api/finance/month-close", json={"period": "2026-03", "require_confirm": False}, headers=wrong_headers),
        ):
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == ErrorCode.ACCOUNT_ACCESS_DENIED.value
        db.expire_all()
        assert db.query(AccountPeriod).count() == period_count
        assert {_move_fingerprint(m) for m in db.query(AccountMove).all()} == original_moves
        # 历史 25% 时代计提（人工身份），本月累计亏损 → 目标 0、有待冲回额
        _seed_profit(db, client, datetime(2026, 3, 20), revenue="1000")
        r_pending = _calc(db, "2026-03")
        _seed_historical_tax_move(db, "2026-03", reverse=False,
                       amount=r_pending.tax_payable_l2, tag="seed_v90")
        _seed_profit(db, client, datetime(2026, 3, 25), cost="5000")

        r_before = _calc(db, "2026-03")
        assert r_before.profit_l2 < 0
        assert r_before.tax_payable_l2 == Decimal("0")
        assert r_before.delta_l2 < 0, "场景自检：有待冲回额"
        assert r_before.qualification_status == "pending_review"
        assert r_before.small_micro_unconfirmed is True
        assert r_before.postable is False, "待核亏损的冲回不得被判为可过账"

        moves_before = db.query(AccountMove).count()
        original_moves = {_move_fingerprint(m) for m in db.query(AccountMove).all()}
        period_count = db.query(AccountPeriod).count()
        tax_before = _tax_family_ids(db)
        preview_before = _preview(db, client, "2026-03")
        assert preview_before["can_close"] is False
        assert Decimal(str(preview_before["projected_income_tax"]["delta"])) < 0

        # 拥有本账套权限的真实调用必须命中资格闸门，而非未登录拒绝。
        _close(db, client, "2026-03", expected_error=ErrorCode.INCOME_TAX_QUALIFICATION_PENDING)
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before, "失败事务无副作用"
        assert {_move_fingerprint(m) for m in db.query(AccountMove).all()} == original_moves
        assert db.query(AccountPeriod).count() == period_count
        assert _tax_family_ids(db) == tax_before
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value) == []
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value).count() == 0

class TestPendingLossZeroDeltaPasses:
    """待核 + 亏损 + delta==0 → 放行结转，仍回显待核。"""

    def test_pending_loss_with_zero_delta_passes_but_stays_unconfirmed(self, db, client):
        """待核 + 亏损 + 已计提恰为 0（delta==0）→ 放行结转，仍回显待核。"""
        _make_pending_account(db)
        _seed_profit(db, client, datetime(2026, 3, 20), cost="5000")

        r_before = _calc(db, "2026-03")
        assert r_before.profit_l2 < 0
        assert r_before.delta_l2 == Decimal("0")
        assert r_before.postable is True

        result = _close(db, client, "2026-03")

        assert result["status"] == "ok"
        assert result["income_tax_unconfirmed"] is True, "亏损分支不得丢掉待核标记"
        assert _moves_of_type(db, EntityType.TAX_INCOME.value) == []
        assert _moves_of_type(db, EntityType.TAX_INCOME_REVERSAL.value) == []
        # 损益结转照常完成
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value).count() >= 1

class TestPendingLossPreviewReportsUnconfirmed:
    """预检不得把待核亏损读成「资格已确认」。"""

    def test_pending_loss_preview_reports_unconfirmed(self, db, client):
        """预检同样不得把待核亏损读成「资格已确认」。"""
        _make_pending_account(db)
        _seed_profit(db, client, datetime(2026, 3, 20), cost="5000")

        preview = _preview(db, client, "2026-03")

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

    def test_prior_year_loss_reverses_accrual(self, db, client):
        # factories 默认已种 2025 annual 口径「已核实符合」事实（12 月月结走 annual）
        ensure_default_account(db, account_id=1)

        _seed_profit(db, client, datetime(2025, 6, 20), revenue="4000")
        from engine_tax import TaxAccrualEngine
        accrual = TaxAccrualEngine(db).execute(1, "2025-12", is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, "2025-12"))
        assert accrual["status"] == "ok"
        db.commit()  # 历史专项引擎前置事实必须先提交，后续真实费用才能入账。
        original = _move_fingerprint(_moves_of_type(db, EntityType.TAX_INCOME.value)[0])
        posted = _calc(db, "2025-12").posted_l2
        assert posted > 0

        # 2026 年补结 2025 年 12 月：新增成本把 2025 年累计利润打到亏损
        _seed_profit(db, client, datetime(2025, 7, 20), cost=str(posted * 200))
        r_before = _calc(db, "2025-12")
        assert r_before.profit_l2 < 0
        assert r_before.tax_payable_l2 == Decimal("0")
        assert r_before.delta_l2 == -posted

        result = TaxAccrualEngine(db).execute(1, "2025-12", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2025-12"))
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
        assert str(prior_reversals[0].date_l1)[:10] == "2025-12-31"
        assert _move_fingerprint(_moves_of_type(db, EntityType.TAX_INCOME.value)[0]) == original