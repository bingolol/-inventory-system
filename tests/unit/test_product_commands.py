"""P0 合规性测试：商品命令 — 禁止 initial_stock、库存非负约束"""

import pytest
from decimal import Decimal

from database import SessionLocal, init_db, set_maintenance_mode
from commands.base import dispatch
from commands.product_commands import CreateProduct, AdjustInventory
from errors import BusinessError


@pytest.fixture(autouse=True)
def _init():
    set_maintenance_mode(True)
    init_db()
    set_maintenance_mode(False)

@pytest.fixture
def command_db():
    """专用 fixture：需要 SessionLocal、写令牌与默认账本种子，不能复用共享内存 fixture。"""
    from database import _request_write_perm
    token = _request_write_perm.set(True)
    s = SessionLocal()
    try:
        from tests.factories import ensure_default_account
        ensure_default_account(s, account_id=1)
        yield s
    finally:
        s.close()
        _request_write_perm.reset(token)


# 此账本由上面的 command_db 专用 fixture 显式建立。
ACCOUNT_ID = 1
OPERATOR = "test"


class TestProductCommands:
    """商品命令合规测试"""

    def test_create_product_no_inventory(self, command_db):
        """创建商品不产生库存记录"""
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID,
            operator=OPERATOR,
            name="合规测试商品",
            sku="COMPLIANCE-001",
            unit="个",
            purchase_price=Decimal("100"),
            sale_price=Decimal("150"),
        ), command_db)
        command_db.commit()

        from models import Inventory
        inv = command_db.query(Inventory).filter(
            Inventory.product_id == product.id
        ).first()
        assert inv is None, "商品创建不应产生库存记录"

    def test_inventory_non_negative(self, command_db):
        """库存调整不能导致负数"""
        from models import Product
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="负库存测试", sku="NEG-001",
            purchase_price=10, sale_price=20,
        ), command_db)
        command_db.commit()

        with pytest.raises(BusinessError) as exc:
            dispatch(AdjustInventory(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                product_id=product.id, quantity=-5,
                reason="测试负库存",
            ), command_db)
        assert "库存" in str(exc.value)

    def test_adjustment_positive_ok(self, command_db):
        """正向库存调整正常执行"""
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="调整测试", sku="ADJ-001",
            purchase_price=10, sale_price=20,
        ), command_db)
        command_db.commit()

        result = dispatch(AdjustInventory(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            product_id=product.id, quantity=100,
            adjust_date="2026-01-15",
            reason="初始化",
        ), command_db)
        command_db.commit()
        assert result is not None
