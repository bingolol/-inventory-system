"""商品命令回归：期初库存入口已收编到期初余额、库存非负约束"""

import pytest
from decimal import Decimal

import models
from commands.base import dispatch
from commands.product_commands import CreateProduct, AdjustInventory
from commands.finance_commands import CreateOpeningBalance
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from errors import BusinessError, ErrorCode


@pytest.fixture
def command_db(signed_db):
    return signed_db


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
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="负库存测试", sku="NEG-001",
            purchase_price=10, sale_price=20,
        track_inventory=True), command_db)
        command_db.commit()

        with pytest.raises(BusinessError) as exc:
            dispatch(AdjustInventory(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                product_id=product.id, quantity=-5, adjust_date="2026-01-15",
                idempotency_key="negative-adjustment",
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

    @pytest.mark.parametrize("cost", [None, 0, -1])
    def test_gain_requires_source_when_no_stock_cost(self, command_db, cost):
        """没有账面成本时不以商品档案中的参考进价代替实际盘盈估值。"""
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR, name="待估值商品",
            sku="UNCOSTED", purchase_price=19, sale_price=21, track_inventory=True,
        ), command_db)
        product_id = product.id
        with pytest.raises(BusinessError) as failed:
            dispatch(AdjustInventory(
                account_id=ACCOUNT_ID, operator=OPERATOR, product_id=product_id,
                quantity=3, adjust_date="2026-01-15", reason="核对仓库实物",
                unit_cost=cost, gain_account_code="6601", idempotency_key="count-unpriced",
            ), command_db)
        assert failed.value.code == ErrorCode.VALIDATION_ERROR
        assert "估值" in failed.value.data["details"]
        assert command_db.query(models.StockMove).filter_by(product_id=product_id).count() == 0

    def test_gain_with_explicit_cost_but_without_classification_is_rejected(self, command_db):
        product = dispatch(CreateProduct(account_id=ACCOUNT_ID, operator=OPERATOR, name="无分类商品",
            sku="UNCLASSIFIED", purchase_price=10, sale_price=20, track_inventory=True), command_db)
        before = command_db.query(AccountMove).count()
        with pytest.raises(BusinessError) as failed:
            dispatch(AdjustInventory(account_id=ACCOUNT_ID, operator=OPERATOR, product_id=product.id,
                quantity=100, unit_cost=10, adjust_date="2026-01-15", reason="实物盘盈待核分类",
                gain_account_code="6601", idempotency_key="unclassified-adjustment"), command_db)
        assert failed.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert failed.value.data["field"] == "inventory_account_code"
        assert command_db.query(models.StockMove).filter_by(account_id=ACCOUNT_ID, product_id=product.id).count() == 0
        assert command_db.query(models.Inventory).filter_by(account_id=ACCOUNT_ID, product_id=product.id).count() == 0
        assert command_db.query(AccountMove).count() == before

    def test_adjustment_positive_ok(self, command_db):
        """正向库存调整正常执行"""
        product = dispatch(CreateProduct(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            name="调整测试", sku="ADJ-001",
            purchase_price=10, sale_price=20,
        track_inventory=True), command_db)
        command_db.commit()

        # One actual opening unit establishes the class; keep the original gain of 100 units.
        opening = dispatch(CreateOpeningBalance(
            account_id=ACCOUNT_ID, operator=OPERATOR, date="2026-01-01",
            bank_balance=Decimal("0"), bank_items=[],
            inventory_value=Decimal("10"), paid_in_capital=Decimal("10"),
            items=[{"product_id": product.id, "quantity": 1, "unit_cost": Decimal("10")}],
        ), command_db)
        stock = command_db.query(models.StockMove).filter_by(account_id=ACCOUNT_ID, product_id=product.id,
                                                                source_type="product_opening").one()
        assert stock.source_id == opening.id and stock.quantity_l1 == 1
        assert stock.total_cost_l2 == Decimal("10")
        result = dispatch(AdjustInventory(
            account_id=ACCOUNT_ID, operator=OPERATOR,
            product_id=product.id, quantity=101, unit_cost=10,
            idempotency_key="positive-adjustment",
            adjust_date="2026-01-15",
            reason="初始化",
        gain_account_code='6601'), command_db)
        command_db.commit()
        assert result is not None
        from models import StockMove as SM
        move = command_db.query(SM).filter_by(account_id=ACCOUNT_ID, product_id=product.id,
                                               source_type="inventory_adjustment").one()
        assert move.quantity_l1 == 100, "调整未落 StockMove"
        assert move.total_cost_l2 == Decimal("1000")
        from models import Inventory as Inv
        inv = command_db.query(Inv).filter(Inv.product_id == product.id).one()
        assert inv.quantity_l4 == 101, "1个已核期初 + 100个盘盈"
        assert inv.total_value_l4 == Decimal("1010")
        ledger = command_db.query(Ledger).join(models.Account, Ledger.account_uid == models.Account.ledger_uid).filter(
            models.Account.id == ACCOUNT_ID).one()
        voucher = command_db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="inventory_adjustment",
                                                           source_id=move.source_id, state="posted").one()
        lines = {account.code: (line.debit_l2, line.credit_l2)
                 for line, account in command_db.query(AccountMoveLine, LedgerAccount).join(
                     LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
                     AccountMoveLine.move_id == voucher.id).all()}
        assert lines == {"1405": (Decimal("1000"), Decimal("0")), "1901": (Decimal("0"), Decimal("1000"))}

    @pytest.mark.parametrize("extra,tag", [
        ({}, "NO-DATE"),
        ({"initial_stock_date": "2026-01-15"}, "DATE-OK"),
        ({"initial_stock_date": "2026/01/15"}, "DATE-BAD"),
    ])
    def test_create_product_rejects_initial_stock(self, command_db, extra, tag):
        """商品建档不再接受期初库存：这条路只写库存流水、不写凭证（有货无账）。

        期初存货统一走 CreateOpeningBalance 的 items——总账 1405 与库存明细
        在同一事务、同一 source_id 落库。原来挂在商品建档上的三条口径随业务迁走：
        BR-21 的「业务日期必填、不许 now() 兜底」与 P-6 的「0 成本拒绝」
        现在由期初余额的 date / unit_cost 承担（见 test_opening_balance_inventory_items）。
        """
        before = command_db.query(models.Product).count()
        with pytest.raises(BusinessError) as exc:
            dispatch(CreateProduct(
                account_id=ACCOUNT_ID, operator=OPERATOR,
                name="期初库存被拒", sku=f"OPEN-REJECT-{tag}",
                purchase_price=10, sale_price=20,
                initial_stock=10, track_inventory=True, **extra), command_db)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR
        assert "initial_stock" in exc.value.data.get("details", "")
        assert command_db.query(models.Product).count() == before, "被拒后不应落下商品行"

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
        from test_support.command_session import signed_in
        with signed_in(command_db, 2):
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
