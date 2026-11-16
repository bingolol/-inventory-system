"""商品命令回归：期初库存业务日期（BR-21）、库存非负约束"""

import pytest
from datetime import datetime
from decimal import Decimal

import models
from database import SessionLocal, init_db, set_maintenance_mode
from commands.base import dispatch
from commands.product_commands import CreateProduct, AdjustInventory
from errors import BusinessError, ErrorCode


@pytest.fixture(autouse=True)
def _init():
    set_maintenance_mode(True)
    init_db()
    set_maintenance_mode(False)

@pytest.fixture
def command_db():
    """专用 fixture：需要 SessionLocal、写令牌与默认账本种子，不能复用共享内存 fixture。

    「未提交视图」语义：整条用例共享一个 savepoint 事务，测试里的 commit() 只提交
    savepoint，夹具末尾连同外层事务一起回滚，不向工作区库留下任何行。
    要验证「落库后另一会话/API 可见」，必须另用真提交夹具（tests/integration 的 client）。
    """
    from sqlalchemy.orm import Session
    from database import _request_write_perm
    token = _request_write_perm.set(True)
    engine = SessionLocal.kw["bind"]
    conn = engine.connect()
    trans = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    try:
        from tests.factories import ensure_default_account
        ensure_default_account(s, account_id=1)
        yield s
    finally:
        s.close()
        trans.rollback()
        conn.close()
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
        track_inventory=True), command_db)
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
        track_inventory=True), command_db)
        command_db.commit()

        with pytest.raises(BusinessError) as exc:
            dispatch(AdjustInventory(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                product_id=product.id, quantity=-5,
                reason="测试负库存",
            gain_account_code='6601'), command_db)
        # 钉错误码：只断「库存」二字时，任何含该词的错误都能让这条绿
        assert exc.value.code is ErrorCode.VALIDATION_ERROR, exc.value.code
        assert "不能为负" in exc.value.data["details"], exc.value.data
        # 被拒后库存必须没变（不能留半截调整）
        command_db.expire_all()
        inv = command_db.query(models.Inventory).filter(
            models.Inventory.product_id == product.id).first()
        assert inv is None or inv.quantity_l4 == 0, (
            f"负库存被拒后库存不应变化：{None if inv is None else inv.quantity_l4}")

    def test_adjustment_positive_ok(self, command_db):
        """正向库存调整正常执行"""
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="调整测试", sku="ADJ-001",
            purchase_price=10, sale_price=20,
        track_inventory=True), command_db)
        command_db.commit()

        result = dispatch(AdjustInventory(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            product_id=product.id, quantity=100,
            adjust_date="2026-01-15",
            reason="初始化",
        gain_account_code='6601'), command_db)
        command_db.commit()
        assert result is not None
        from models import StockMove as SM
        move = command_db.query(SM).filter(SM.product_id == product.id).first()
        assert move is not None and move.quantity_l1 == 100, "调整未落 StockMove"
        from models import Inventory as Inv
        inv = command_db.query(Inv).filter(Inv.product_id == product.id).first()
        assert inv is not None and inv.quantity_l4 == 100, "调整未更新 Inventory"

    def test_create_product_initial_stock_records_given_date(self, command_db):
        """期初库存流水日期取调用方显式传入的业务日期，而不是系统当前时间"""
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="期初库存测试", sku="OPEN-001",
            purchase_price=10, sale_price=20,
            initial_stock=10, initial_stock_date="2026-01-15",
        track_inventory=True), command_db)
        command_db.commit()

        from models import StockMove
        from operation_result import EntityType
        move = command_db.query(StockMove).filter(
            StockMove.account_id == ACCOUNT_ID,
            StockMove.product_id == product.id,
            StockMove.source_type == EntityType.PRODUCT_OPENING.value,
        ).one()
        assert move.move_date_l1 == datetime(2026, 1, 15)
        assert move.quantity_l1 == 10

    def test_create_product_initial_stock_requires_date(self, command_db):
        """BR-21：期初库存不提供业务日期时拒绝，禁止 datetime.now() 兜底"""
        with pytest.raises(BusinessError) as exc:
            dispatch(CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name="期初无日期", sku="OPEN-002",
                purchase_price=10, sale_price=20,
                initial_stock=5,
            track_inventory=True), command_db)
        assert "期初库存日期" in str(exc.value)

    def test_create_product_initial_stock_rejects_bad_date(self, command_db):
        """期初库存日期格式非法时拒绝，且不落商品行。"""
        before = command_db.query(models.Product).count()
        with pytest.raises(BusinessError) as exc:
            dispatch(CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name="期初日期非法", sku="OPEN-003",
                purchase_price=10, sale_price=20,
                initial_stock=5, initial_stock_date="2026/01/15",
            track_inventory=True), command_db)
        assert "格式无效" in str(exc.value)
        # docstring 承诺「不落商品」：拒单后商品表不得新增行
        assert command_db.query(models.Product).count() == before, \
            "日期非法被拒后不应落下商品行"

    @pytest.mark.parametrize("zero_price", [None, 0])
    def test_create_product_initial_stock_rejects_zero_cost(self, command_db, zero_price):
        """P-6：期初入库 0 成本静默通过改为显式拒绝（对齐盘盈零成本拒绝口径）。

        purchase_price 缺失/为 0 时原实现按 0 成本入账，期初库存无成本基础；
        与盘盈入库的零成本拦截同口径：先建立成本，或去掉期初库存走采购入库。
        """
        with pytest.raises(BusinessError) as exc:
            dispatch(CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name="期初零成本", sku=f"OPEN-ZERO-{zero_price}",
                purchase_price=zero_price, sale_price=20,
                initial_stock=10, initial_stock_date="2026-01-15",
            track_inventory=True), command_db)
        assert "期初" in str(exc.value) and "成本" in str(exc.value)
        command_db.rollback()

    def test_create_product_initial_stock_with_cost_ok(self, command_db):
        """P-6 反向用例：有成本基期初入库照常成功，守卫不堵合法路径"""
        from models import StockMove
        from operation_result import EntityType
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="期初有成本", sku="OPEN-COSTED",
            purchase_price=10, sale_price=20,
            initial_stock=10, initial_stock_date="2026-01-15",
        track_inventory=True), command_db)
        command_db.commit()
        move = command_db.query(StockMove).filter(
            StockMove.source_type == EntityType.PRODUCT_OPENING.value,
            StockMove.product_id == product.id,
        ).one()
        assert move.total_cost_l2 == Decimal("100.00")

    def test_create_product_requires_sku(self, command_db):
        """SKU 同账本必填：纯空白不允许落库。"""
        with pytest.raises(BusinessError) as exc:
            dispatch(CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name="无编码商品", sku="   ",
                purchase_price=10, sale_price=20,
                track_inventory=True), command_db)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR
        assert "sku" in exc.value.data.get("details", "").lower()

    def test_create_product_duplicate_sku_rejected(self, command_db):
        """同一账本内 SKU 归一化后重复：拒绝并指出冲突商品。"""
        from models import Product
        first = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="编码冲突甲", sku="dup-sku-001",
            purchase_price=10, sale_price=20,
            track_inventory=True), command_db)
        command_db.commit()
        assert first.sku == "DUP-SKU-001", "SKU 落库前必须归一化为大写"

        with pytest.raises(BusinessError) as exc:
            dispatch(CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name="编码冲突乙", sku=" ＤＵＰ－ＳＫＵ－００１ ",
                purchase_price=10, sale_price=20,
                track_inventory=True), command_db)
        assert exc.value.code == ErrorCode.PRODUCT_SKU_DUPLICATE
        assert exc.value.data["product_id"] == first.id
        assert exc.value.data["name"] == "编码冲突甲"

    def test_create_product_same_name_allowed_with_warning(self, command_db):
        """商品名不做唯一：重名创建成功，只附带提示。"""
        first = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="重名商品", sku="NAME-DUP-001",
            purchase_price=10, sale_price=20,
            track_inventory=True), command_db)
        second = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="重名商品", sku="NAME-DUP-002",
            purchase_price=10, sale_price=20,
            track_inventory=True), command_db)
        command_db.commit()
        warning = getattr(second, "duplicate_name_warning", None)
        assert warning is not None
        assert warning["product_id"] == first.id
        assert warning["field"] == "name"

    def test_same_sku_allowed_in_another_account(self, command_db):
        """唯一性限定在同一账本内：另一个账本可以用相同 SKU。"""
        from tests.factories import ensure_default_account
        ensure_default_account(command_db, account_id=2, name="测试账本2", code="test2")
        dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="账本1商品", sku="SHARED-SKU",
            purchase_price=10, sale_price=20,
            track_inventory=True), command_db)
        second = dispatch(CreateProduct(
            account_id=2, operator=OPERATOR,
            name="账本2商品", sku="SHARED-SKU",
            purchase_price=10, sale_price=20,
            track_inventory=True), command_db)
        command_db.commit()
        assert second.account_id == 2
        # 跨账本唯一性的正向判据：两个账本各留一条、SKU 都是原值
        command_db.expire_all()
        rows = command_db.query(models.Product).filter(
            models.Product.sku == "SHARED-SKU").all()
        assert len(rows) == 2, f"两个账本应各留一条同 SKU 商品，实际 {len(rows)}"
        assert {row.account_id for row in rows} == {1, 2}, (
            f"账本归属不对：{[row.account_id for row in rows]}")
        assert all(row.sku == "SHARED-SKU" for row in rows), (
            f"SKU 被改写：{[row.sku for row in rows]}")


class TestProductSkuNotBlankAtDbLevel:
    """裸 SQL 绕过应用层归一化时，DB CHECK 必须挡住空串/纯空白 SKU。"""

    def _insert_raw(self, command_db, sku):
        from sqlalchemy import text
        command_db.execute(text(
            "INSERT INTO products (account_id, name, sku, track_inventory_l3) "
            "VALUES (:account_id, :name, :sku, 1)"
        ), {"account_id": ACCOUNT_ID, "name": "裸写空SKU", "sku": sku})

    def test_raw_sql_empty_sku_rejected(self, command_db):
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError) as exc:
            self._insert_raw(command_db, "")
        assert "ck_products_sku_not_blank" in str(exc.value)

    def test_raw_sql_whitespace_sku_rejected(self, command_db):
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError) as exc:
            self._insert_raw(command_db, "   ")
        assert "ck_products_sku_not_blank" in str(exc.value)

    def test_raw_sql_sku_survives_trim_ok(self, command_db):
        """CHECK 只挡 trim 后为空；带空白的正常 SKU 仍允许落库。

        不提交：写入会留给同一 worker 后续用例的应用启动迁移（uq_products_sku
        会把它判成未归一化行并阻断启动），fixture 关闭时随事务回滚。
        """
        from sqlalchemy import text
        self._insert_raw(command_db, " RAW-SKU-001 ")
        stored = command_db.execute(text(
            "SELECT sku FROM products WHERE sku = ' RAW-SKU-001 '"
        )).scalar_one()
        assert stored == " RAW-SKU-001 "
