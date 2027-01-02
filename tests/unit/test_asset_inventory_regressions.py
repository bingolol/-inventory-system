"""资产与库存回归 — 自 test_audit_fixes.py 拆分（#120 S-1）

覆盖：
  #7  固定资产处置日期默认 today (P1)
  #8  盘盈盘亏科目错挂 (P1)
  #6  库存红冲 None 兜底 (P2)
"""
import pytest
from test_support import command_session as command_fixtures
from commands.base import dispatch
from datetime import datetime, date
from decimal import Decimal

from models import Account, Product, PurchaseOrder, Inventory, StockMove, FixedAsset, BankAccount, BankTransaction
from models_finance import Ledger, LedgerAccount, AccountMove
from tests.factories import ensure_identity_baseline
from engine_inventory import InventoryEngine
from engine_fixed_asset import FixedAssetEngine
from finance_integration import CHART_OF_ACCOUNTS
from commands.product_commands import AdjustInventory, CreateProduct
from commands.finance_commands import CreateOpeningBalance
from enums import OrderType, PaymentStatus, OrderStatus
from errors import BusinessError, ErrorCode


# ═══════════════════════════════════════════════════════════
# 公共 fixture 与辅助
# ═══════════════════════════════════════════════════════════

db = command_fixtures.command_session


@pytest.fixture
def small_scale_account(db):
    """小规模纳税人账本"""
    a = Account(id=1, name="小规模测试", type="company", code="ss-test",
                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    db.commit()
    with command_fixtures.signed_in(db, a.id):
        yield a


@pytest.fixture
def ledger(db, small_scale_account):
    l = Ledger(id=1, name="小规模账本", type="company", code="ss-test",
               taxpayer_type_l3="small_scale", account_uid=small_scale_account.ledger_uid)
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def full_accts(db, ledger):
    """创建全部科目（含 1901 待处理财产损溢）"""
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
def product(db, small_scale_account):
    p = Product(id=1, account_id=1, name="测试商品", sku="T-001",
                purchase_price_l3=Decimal("100"), sale_price_l3=Decimal("200"),
                track_inventory_l3=True)
    db.add(p)
    db.flush()
    # 初始库存
    inv = Inventory(account_id=1, product_id=1, quantity_l4=100,
                    average_cost_l4=Decimal("100"), total_value_l4=Decimal("10000"))
    db.add(inv)
    db.flush()
    # AS-03: 库存真相源为 StockMove，必须保留一条期初流水与 Inventory 缓存一致
    db.add(StockMove(
        account_id=1, product_id=1,
        quantity_l1=Decimal("100"), unit_cost_l2=Decimal("100"),
        total_cost_l2=Decimal("10000"), source_type="inventory_adjustment",
        source_id=0, move_date_l1=datetime(2026, 1, 1),
    ))
    db.commit()
    return p


@pytest.fixture
def classified_product(db, small_scale_account, ledger, full_accts):
    """Real allocated opening establishes stock class without treating an old adjustment as an anchor."""
    p = dispatch(CreateProduct(account_id=1, operator="user", name="已核期初商品", sku="CLASSIFIED-001",
                               category="库存商品", unit="件", purchase_price=100, sale_price=200,
                               track_inventory=True), db)
    assert p.id == 1
    opening = dispatch(CreateOpeningBalance(
        account_id=1, operator="user", date="2026-01-01",
        bank_balance=Decimal("0"), bank_items=[],
        inventory_value=Decimal("10000"), paid_in_capital=Decimal("10000"),
        items=[{"product_id": p.id, "quantity": 100, "unit_cost": Decimal("100")}],
    ), db)
    db.flush()
    stock = db.query(StockMove).filter_by(account_id=1, product_id=p.id, source_type="product_opening").one()
    assert stock.source_id == opening.id and stock.quantity_l1 == 100
    assert stock.total_cost_l2 == Decimal("10000")
    voucher = db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="opening_balance",
                                              source_id=opening.id, state="posted").one()
    assert _get_line_map(db, voucher.id)["1405"]["debit"] == Decimal("10000")
    db.commit()
    return p


def _get_line_map(db, move_id):
    """获取凭证分录 {code: {debit, credit}}"""
    from models_finance import AccountMoveLine
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == move_id
    ).all()
    result = {}
    for line in lines:
        la = db.query(LedgerAccount).filter(
            LedgerAccount.id == line.ledger_account_id
        ).first()
        if la:
            result[la.code] = {
                "debit": Decimal(str(line.debit_l2)),
                "credit": Decimal(str(line.credit_l2)),
            }
    return result


# ═══════════════════════════════════════════════════════════
# #7: 固定资产处置日期默认 today (P1)
# ═══════════════════════════════════════════════════════════

class TestFix7DisposalDateRequired:
    """验证处置日期必填"""

    @pytest.fixture
    def asset(self, db, small_scale_account, ledger, full_accts):
        asset = FixedAsset(
            account_id=1, asset_code="FA-001", name="测试设备",
            category="机器设备", original_value_l1=Decimal("120000"),
            salvage_rate_l3=Decimal("0.05"), useful_life_l3=60,
            depreciation_method_l3="年限平均法",
            start_date_l1=date(2025, 1, 1),
            accumulated_depreciation_l4=Decimal("0"),
            status="在用",
        )
        db.add(asset)
        db.commit()
        engine = FixedAssetEngine(db, account_id=asset.account_id)
        for offset in range(12):
            period = f"{2025 + (offset + 1) // 12}-{(offset + 1) % 12 + 1:02d}"
            assert engine.record_depreciation(asset.id, period).amount_l2 == Decimal("1900")
        db.commit()
        assert asset.accumulated_depreciation_l4 == Decimal("22800")
        return asset

    def test_disposal_without_date_raises(self, db, asset):
        """不传 disposal_date 应抛异常"""
        eng = FixedAssetEngine(db, account_id=1)
        with pytest.raises(BusinessError) as exc_info:
            eng.record_disposal(asset.id, disposal_price=Decimal("50000"))
        # 钉错误码 + details 关键词：原来 `or` 两侧本质同一句话，
        # 只要任意一侧含词就过，且不钉 code
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR, exc_info.value.code
        assert "处置日期" in exc_info.value.data["details"], exc_info.value.data

    def test_disposal_with_explicit_date(self, db, asset):
        """传入 disposal_date 应正常处置"""
        bank = BankAccount(account_id=1, bank_name="合成处置银行", account_number="SYNTH-DATE", balance_l4=Decimal("0"))
        db.add(bank)
        db.flush()
        eng = FixedAssetEngine(db, account_id=1)
        eng.record_disposal(
            asset.id,
            disposal_price=Decimal("50000"),
            disposal_date=date(2026, 6, 15),
            bank_account_id=bank.id,
        )
        assert bank.balance_l4 == Decimal("50000")
        tx = db.query(BankTransaction).filter_by(account_id=asset.account_id, source_type="fixed_asset_disposal",
                                                 source_id=asset.id).one()
        assert tx.amount_l1 == Decimal("50000")
        db.refresh(tx)
        assert tx.transaction_date_l1.date() == date(2026, 6, 15)
        db.flush()

        # 验证资产状态
        updated = db.query(FixedAsset).filter(FixedAsset.id == asset.id).first()
        assert updated.status == "报废"

        # 验证凭证日期正确
        move = db.query(AccountMove).filter(
            AccountMove.source_type == "fixed_asset_disposal",
            AccountMove.source_id == asset.id,
        ).first()
        assert move is not None
        assert move.date_l1 == date(2026, 6, 15)


# ═══════════════════════════════════════════════════════════
# #8: 盘盈盘亏科目错挂 (P1)
# ═══════════════════════════════════════════════════════════

class TestFix8InventoryAdjustmentAccount:
    """验证盘盈盘亏挂 1901 而非 6601"""

    def test_1901_account_exists_in_chart(self):
        """科目表中应包含 1901"""
        codes = [c[0] for c in CHART_OF_ACCOUNTS]
        assert "1901" in codes

    def test_inventory_loss_uses_1901(
        self, db, small_scale_account, ledger, full_accts, classified_product
    ):
        """盘亏应借 1901 而非 6601"""
        cmd = AdjustInventory(
            account_id=1, product_id=1, quantity=90,
            reason="盘亏测试", idempotency_key="loss-count-20260615",
            adjust_date="2026-06-15",
            gain_account_code='6601', operator="user")
        dispatch(cmd, db)
        db.flush()

        # 查找调整凭证（source_type=inventory_adjustment）
        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "inventory_adjustment",
        ).all()
        assert len(moves) == 1
        move = moves[0]
        assert move.move_type == "inventory_loss"

        # 盘亏：借 1901，不能直接进 6601
        lines = _get_line_map(db, move.id)
        assert lines["1901"]["debit"] == Decimal("1000.00")
        assert "6601" not in lines

    def test_inventory_gain_uses_1901(
        self, db, small_scale_account, ledger, full_accts, classified_product
    ):
        """盘盈应贷 1901 而非 6601"""
        cmd = AdjustInventory(
            account_id=1, product_id=1, quantity=110,
            reason="盘盈测试", unit_cost=100, idempotency_key="gain-count-20260615",
            adjust_date="2026-06-15",
            gain_account_code='6601', operator="user")
        dispatch(cmd, db)
        db.flush()

        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "inventory_adjustment",
        ).all()
        assert len(moves) == 1
        move = moves[0]
        assert move.move_type == "inventory_gain"

        lines = _get_line_map(db, move.id)
        assert lines["1901"]["credit"] == Decimal("1000.00")
        assert "6601" not in lines


# ═══════════════════════════════════════════════════════════
# #6: 库存红冲 None 兜底 (P2)
# ═══════════════════════════════════════════════════════════

class TestFix6ReverseNoneOriginal:
    """验证 original 为 None 时抛异常"""

    def test_reverse_without_original_raises(
        self, db, small_scale_account, product
    ):
        """找不到原始 StockMove 时应抛 BusinessError"""
        eng = InventoryEngine(db)
        with pytest.raises(BusinessError) as exc:
            eng.reverse(
                operator="fixture-stock", account_id=1, product_id=1, quantity=5,
                unit_cost=Decimal("100"),
                source_type="sale_order", source_id=99999,  # 不存在的 source_id
            )
        # 钉错误码：只断 BusinessError 时，账户不存在之类的同类错误也会绿
        assert exc.value.code is ErrorCode.VALIDATION_ERROR, exc.value.code

    def test_reverse_with_original_works(
        self, db, small_scale_account, product
    ):
        """有原始 StockMove 时应正常红冲"""
        # 创建采购单（_get_move_date 需要从源单据读取日期）
        # 不自造主键：由数据库自增分配，避免与其它用例的 id=1 冲突
        po = PurchaseOrder(
            account_id=1, order_no="PO-TEST-1",
            order_type=OrderType.RETAIL, payment_status=PaymentStatus.UNPAID,
            status=OrderStatus.COMPLETED,
            purchase_date_l1=datetime(2026, 6, 15),
        payment_method='company',
        )
        db.add(po)
        db.flush()

        # 先入库
        eng = InventoryEngine(db)
        eng.inbound(
            operator="fixture-stock", account_id=1, product_id=1, quantity=20,
            unit_price=Decimal("100"),
            source_type="purchase_order", source_id=1,
            move_date=datetime(2026, 6, 15),
        )
        db.flush()

        # 红冲入库
        eng.reverse(
            operator="fixture-stock", account_id=1, product_id=1, quantity=5,
            unit_cost=Decimal("100"),
            source_type="purchase_order", source_id=1,
        )
        db.flush()

        # 验证冲红流水存在
        rev_move = db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.source_id == 1,
        ).first()
        assert rev_move is not None
        assert rev_move.quantity_l1 < 0  # 入库红冲为负
