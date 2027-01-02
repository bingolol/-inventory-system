"""#72 库存盘盈盘亏两阶段 — 1901 过渡 + 审批转销"""
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

from commands.base import dispatch
from test_support.command_session import signed_in
from commands.finance_commands import CreateOpeningBalance
from commands.product_commands import (
    CreateProduct,
    AdjustInventory,
    ApproveInventoryAdjustment,
    ReverseInventoryAdjustment,
)
from errors import BusinessError, ErrorCode
from finance_integration import CHART_OF_ACCOUNTS
from models import Account, Inventory, StockMove
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType


db = command_fixtures.command_session


@pytest.fixture
def small_scale_account(db):
    a = Account(id=1, name="小规模测试", type="company", code="ia-test",
                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def ledger(db, small_scale_account):
    item = Ledger(id=1, account_uid=small_scale_account.ledger_uid, name="小规模账本", type="company", code="ia-test",
                  taxpayer_type_l3="small_scale")
    db.add(item)
    db.commit()
    return item


@pytest.fixture
def full_accts(db, ledger):
    result = {}
    for code, name, atype in CHART_OF_ACCOUNTS:
        la = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                           account_type=atype, is_leaf=True)
        db.add(la)
        db.flush()
        result[code] = la
    db.commit()
    return result


@pytest.fixture
def product(db, small_scale_account, ledger, full_accts):
    """实际同账期初商品明细、库存移动与正式原凭证形成唯一存货归属。"""
    with signed_in(db, small_scale_account.id):
        p = dispatch(CreateProduct(
            account_id=small_scale_account.id, operator="user",
            name="盘点商品", sku="IA-001", unit="件",
            purchase_price=Decimal("100"), sale_price=Decimal("200"),
            track_inventory=True,
        ), db)
        assert p.id == 1 and p.account_id == small_scale_account.id
        opening = dispatch(CreateOpeningBalance(
            account_id=small_scale_account.id, operator="user", date="2026-01-01",
            cash_balance=Decimal("0.00"), bank_balance=Decimal("0.00"), bank_items=[],
            inventory_value=Decimal("10000.00"), paid_in_capital=Decimal("10000.00"),
            items=[{"product_id": p.id, "quantity": 100, "unit_cost": Decimal("100.00")}],
        ), db)
        assert opening.account_id == small_scale_account.id
        assert opening.inventory_value_l1 == Decimal("10000.00")
        stock = db.query(StockMove).filter_by(
            account_id=small_scale_account.id, product_id=p.id,
        ).one()
        assert stock.source_type == EntityType.PRODUCT_OPENING.value
        assert stock.source_id == opening.id
        assert str(stock.move_date_l1)[:10] == "2026-01-01"
        assert (stock.quantity_l1, stock.unit_cost_l2, stock.total_cost_l2) == (
            Decimal("100"), Decimal("100.00"), Decimal("10000.00"))
        inv = db.query(Inventory).filter_by(account_id=small_scale_account.id, product_id=p.id).one()
        assert (inv.quantity_l4, inv.average_cost_l4, inv.total_value_l4) == (
            100, Decimal("100.00"), Decimal("10000.00"))
        original = db.query(AccountMove).filter_by(
            ledger_id=ledger.id, source_type=EntityType.OPENING_BALANCE.value,
            source_id=opening.id, state="posted", is_reversal=False,
        ).one()
        assert str(original.date_l1)[:10] == "2026-01-01"
        assert _net(db, ledger, "1405") == (Decimal("10000.00"), Decimal("0.00"))
        assert _net(db, ledger, "1901") == (Decimal("0.00"), Decimal("0.00"))
        yield p


def _adjust(db, quantity: int, approved: bool = False):
    cmd = AdjustInventory(
        account_id=1, operator="user", product_id=1, quantity=quantity,
        reason="盘点", adjust_date="2026-06-15", unit_cost=100 if quantity > 100 else None,
        approved=approved, idempotency_key="test-count-20260615-1",
    gain_account_code='6601')
    return dispatch(cmd, db)


def _latest_adj_id(db):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == "inventory_adjustment",
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).first()
    return move.source_id


def _net(db, ledger, code, *, adjustment_only=False):
    query = db.query(
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id,
    ).filter(
        LedgerAccount.ledger_id == ledger.id,
        AccountMove.ledger_id == ledger.id,
        LedgerAccount.code == code,
    )
    if adjustment_only:
        query = query.filter(AccountMove.source_type.in_((
            EntityType.INVENTORY_ADJUSTMENT.value, EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value,
        )))
    rows = query.all()
    debit = sum((Decimal(str(r[0] or 0)) for r in rows), Decimal("0"))
    credit = sum((Decimal(str(r[1] or 0)) for r in rows), Decimal("0"))
    return debit, credit


def _types(db, ledger):
    return [m.move_type for m in db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id).all()]


class TestAdjustmentTransitionalVoucher:
    def test_loss_posts_1901_bridge_by_default(self, db, ledger, full_accts, product):
        _adjust(db, 90)
        db.flush()

        assert _net(db, ledger, "1901") == (Decimal("1000.00"), Decimal("0.00"))
        assert _net(db, ledger, "1405", adjustment_only=True) == (Decimal("0.00"), Decimal("1000.00"))
        assert _net(db, ledger, "1405") == (Decimal("10000.00"), Decimal("1000.00"))
        assert _net(db, ledger, "6601") == (Decimal("0"), Decimal("0"))
        assert "inventory_loss" in _types(db, ledger)
        assert "inventory_loss_approved" not in _types(db, ledger)

    def test_gain_posts_1901_bridge_by_default(self, db, ledger, full_accts, product):
        _adjust(db, 110)
        db.flush()

        assert _net(db, ledger, "1901") == (Decimal("0.00"), Decimal("1000.00"))
        assert _net(db, ledger, "1405", adjustment_only=True) == (Decimal("1000.00"), Decimal("0.00"))
        assert _net(db, ledger, "1405") == (Decimal("11000.00"), Decimal("0.00"))
        assert "inventory_gain" in _types(db, ledger)


class TestApprovalTransferOut:
    @pytest.mark.parametrize("disposition,account_code", [
        ("management", "6601"),
        ("compensation", "1221"),
        ("abnormal", "6701"),
    ])
    def test_loss_approval_moves_1901_to_disposition_account(
        self, db, ledger, full_accts, product, disposition, account_code
    ):
        _adjust(db, 90)
        db.flush()
        adj_id = _latest_adj_id(db)

        result = dispatch(ApproveInventoryAdjustment(
            account_id=1, operator="user", product_id=1, adj_id=adj_id,
            disposition=disposition, approve_date="2026-06-30",
        gain_account_code='6601'), db)
        db.flush()

        assert result["direction"] == "loss"
        assert Decimal(str(result["amount"])) == Decimal("1000.00")
        assert _net(db, ledger, "1901") == (Decimal("1000.00"), Decimal("1000.00"))
        assert _net(db, ledger, account_code) == (Decimal("1000.00"), Decimal("0.00"))
        assert "inventory_loss_approved" in _types(db, ledger)

    def test_gain_approval_defaults_to_6601(self, db, ledger, full_accts, product):
        _adjust(db, 110)
        db.flush()
        adj_id = _latest_adj_id(db)

        result = dispatch(ApproveInventoryAdjustment(
            account_id=1, operator="user", product_id=1, adj_id=adj_id,
            disposition="gain", approve_date="2026-06-30",
        gain_account_code='6601'), db)
        db.flush()

        assert result["direction"] == "gain"
        assert _net(db, ledger, "1901") == (Decimal("1000.00"), Decimal("1000.00"))
        assert _net(db, ledger, "6601") == (Decimal("0.00"), Decimal("1000.00"))
        assert "inventory_gain_approved" in _types(db, ledger)

    def test_gain_approval_can_use_6301(self, db, ledger, full_accts, product):
        _adjust(db, 110)
        db.flush()
        adj_id = _latest_adj_id(db)

        dispatch(ApproveInventoryAdjustment(
            account_id=1, operator="user", product_id=1, adj_id=adj_id,
            disposition="gain", approve_date="2026-06-30",
            gain_account_code="6301",
        ), db)
        db.flush()

        assert _net(db, ledger, "6301") == (Decimal("0.00"), Decimal("1000.00"))
        assert _net(db, ledger, "1901") == (Decimal("1000.00"), Decimal("1000.00"))

    def test_double_approval_rejected(self, db, ledger, full_accts, product):
        _adjust(db, 90)
        db.flush()
        adj_id = _latest_adj_id(db)
        dispatch(ApproveInventoryAdjustment(
            account_id=1, operator="user", product_id=1, adj_id=adj_id,
            disposition="management", approve_date="2026-06-30",
        gain_account_code='6601'), db)
        db.flush()

        with pytest.raises(BusinessError) as exc:
            dispatch(ApproveInventoryAdjustment(
                account_id=1, operator="user", product_id=1, adj_id=adj_id,
                disposition="management", approve_date="2026-06-30",
            gain_account_code='6601'), db)
        assert exc.value.code == ErrorCode.INVENTORY_ADJUSTMENT_ALREADY_APPROVED

    def test_direction_mismatch_rejected(self, db, ledger, full_accts, product):
        _adjust(db, 110)
        db.flush()
        adj_id = _latest_adj_id(db)

        with pytest.raises(BusinessError) as exc:
            dispatch(ApproveInventoryAdjustment(
                account_id=1, operator="user", product_id=1, adj_id=adj_id,
                disposition="management", approve_date="2026-06-30",
            gain_account_code='6601'), db)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR

    def test_adjust_with_approved_flag_posts_both_phases(self, db, ledger, full_accts, product):
        _adjust(db, 90, approved=True)
        db.flush()

        assert _net(db, ledger, "1901") == (Decimal("1000.00"), Decimal("1000.00"))
        assert _net(db, ledger, "6601") == (Decimal("1000.00"), Decimal("0.00"))
        types = _types(db, ledger)
        assert "inventory_loss" in types
        assert "inventory_loss_approved" in types


class TestAiGatewayWhitelist:
    def test_approve_endpoint_is_open_to_ai(self):
        """AI 网关真正放行的条件是 `cap.canonical`（ai_gateway 里的门），不是「匹配到某条记录」。

        `_match` 会返回非规范入口（canonical=False 的历史/内部端点），
        只断 `is not None` 时把 `canonical` 改成 False 仍绿。
        """
        from ai_gateway import _match

        approve = _match("POST", "/api/inventory/1/approve")
        assert approve is not None, "审批端点未在 AI 能力表登记"
        assert approve.canonical is True, approve

        adjust = _match("PUT", "/api/inventory/1")
        assert adjust is not None, "库存调整端点未在 AI 能力表登记"
        assert adjust.canonical is True, adjust

        # 负向对照：未登记路径不得被匹配，证明上两条不是恒真
        assert _match("POST", "/api/inventory/1/not-a-real-action") is None


class TestReverseAfterApproval:
    """审批后再冲红：审批凭证与调整凭证都要被冲回。"""

    def test_reversing_adjustment_also_reverses_approval(self, db, ledger, full_accts, product):
        _adjust(db, 90)
        db.flush()
        adj_id = _latest_adj_id(db)
        dispatch(ApproveInventoryAdjustment(
            account_id=1, operator="user", product_id=1, adj_id=adj_id,
            disposition="management", approve_date="2026-06-30",
        gain_account_code='6601'), db)
        db.flush()

        dispatch(ReverseInventoryAdjustment(
            reason="复核原始清点单发现录入错误",
            account_id=1, operator="user", product_id=1, adj_id=adj_id,
        ), db)
        db.flush()

        d1901, c1901 = _net(db, ledger, "1901")
        assert d1901 - c1901 == Decimal("0.00"), "冲红后 1901 应结平"
        assert _net(db, ledger, "6601") == (Decimal("1000.00"), Decimal("1000.00"))
        assert _net(db, ledger, "1405", adjustment_only=True) == (Decimal("1000.00"), Decimal("1000.00"))
        assert _net(db, ledger, "1405") == (Decimal("11000.00"), Decimal("1000.00"))


class TestReverseTwiceRejected:
    """重复冲红守卫：同一调整只能冲一次（与是否审批无关，守卫只看是否已冲红）。"""

    def test_reversing_twice_is_rejected_and_does_not_double_reverse(
            self, db, ledger, full_accts, product):
        _adjust(db, 90)
        db.flush()
        adj_id = _latest_adj_id(db)
        dispatch(ReverseInventoryAdjustment(
            reason="复核原始清点单发现录入错误",
            account_id=1, operator="user", product_id=1, adj_id=adj_id,
        ), db)
        db.flush()
        reversal_count = db.query(AccountMove).filter(
            AccountMove.source_type == "inventory_adjustment",
            AccountMove.source_id == adj_id,
            AccountMove.is_reversal == True,
        ).count()

        with pytest.raises(BusinessError) as exc:
            dispatch(ReverseInventoryAdjustment(
            reason="复核原始清点单发现录入错误",
                account_id=1, operator="user", product_id=1, adj_id=adj_id,
            ), db)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR
        assert "已冲红" in str(exc.value.data)
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "inventory_adjustment",
            AccountMove.source_id == adj_id,
            AccountMove.is_reversal == True,
        ).count() == reversal_count
