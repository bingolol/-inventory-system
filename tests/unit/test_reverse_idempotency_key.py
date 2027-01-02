"""#340 引擎片：reverse() 幂等键加入冲红起因来源两维

幂等键原为 (source_type_reversal, actual_sid, product_id)。不同单据表的主键都是从 1 起的
自增整数，取值域完全重叠：当退货单 id 恰等于某张销售单 id（红票 id 恰等于某张采购单 id）时，
「退货冲红」与「整单取消」两条冲红在旧键下同号，幂等检查误命中 → 静默 return → 库存不回补。
本片把 cause_source_type / cause_source_id 加进幂等查询：起因来源不同即为两次独立冲红。

账本维度不在键内：Product.id 是主键、account_id 非空，一个 product_id 只属于一个账本；
reverse() 进幂等查询前先过 _get_product(account_id, product_id)，跨账本同 product_id 的
调用抛 PRODUCT_NOT_FOUND，走不到幂等查询。test_跨账本同商品调用被拒绝 钉住这个前提。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from engine_inventory import InventoryEngine
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from tests.factories import ensure_default_account, make_product

ACCOUNT_ID = 1
OTHER_ACCOUNT_ID = 2
SALE_ORDER_ID = 5001
PURCHASE_ORDER_ID = 6001
#: 撞号形状：退货单 / 红票的主键取值域与原单重叠，这里取与原单 id 相等的值
COLLIDING_ID = SALE_ORDER_ID
COLLIDING_RED_INVOICE_ID = PURCHASE_ORDER_ID
RETURN_ID = 42
RED_INVOICE_ID = 77


def _dt(day: int) -> datetime:
    return datetime(2026, 6, day)


def _reversals(db, pid: int, rev_source_type: str) -> list:
    return db.query(models.StockMove).filter(
        models.StockMove.product_id == pid,
        models.StockMove.source_type == rev_source_type,
    ).order_by(models.StockMove.id).all()


def _qty(db, pid: int) -> Decimal:
    inv = db.query(models.Inventory).filter(models.Inventory.product_id == pid).one()
    return Decimal(str(inv.quantity_l4))


@pytest.fixture
def seeded(db):
    """账本 1 + 一个商品：采购入库 10 件 @100、销售出库 4 件，给 reverse() 备好冲红基准。"""
    ensure_default_account(db, account_id=ACCOUNT_ID, name="幂等键测试", code="idem-test")
    product = make_product(db, ACCOUNT_ID, purchase_price=Decimal("100"))
    db.commit()
    eng = InventoryEngine(db)
    eng.inbound(ACCOUNT_ID, product.id, 10, Decimal("100"), "purchase_order", 9001,
                operator="fixture-stock", move_date=_dt(1))
    eng.outbound(ACCOUNT_ID, product.id, 4, "sale_order", SALE_ORDER_ID, operator="fixture-stock", move_date=_dt(2))
    db.flush()
    return db, product.id, eng


@pytest.fixture
def seeded_purchase(db):
    """账本 1 + 一个商品：只有采购入库 10 件 @100，供采购族冲红用。"""
    ensure_default_account(db, account_id=ACCOUNT_ID, name="幂等键测试采购", code="idem-po")
    product = make_product(db, ACCOUNT_ID, purchase_price=Decimal("100"))
    db.commit()
    eng = InventoryEngine(db)
    eng.inbound(ACCOUNT_ID, product.id, 10, Decimal("100"), "purchase_order", PURCHASE_ORDER_ID,
                operator="fixture-stock", move_date=_dt(1))
    db.flush()
    return db, product.id, eng


def test_销售退货冲红与整单取消不撞键(seeded):
    """核心回归：退货冲红与整单取消在旧键下同号，起因来源不同必须各写一条。

    两条都不带 force：实盘的整单取消带 force=True 会直接跳过幂等检查，那样第二条无论
    幂等键对不对都会写出来，证明不了键能区分两种冲红。
    """
    db, pid, eng = seeded
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                operator="fixture-stock", source_id_override=COLLIDING_ID,
                cause_source_type=EntityType.SALE_RETURN.value,
                cause_source_id=RETURN_ID,
                move_date=_dt(3))
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                operator="fixture-stock", move_date=_dt(3))
    db.flush()

    rows = _reversals(db, pid, "sale_order_reversal")
    assert len(rows) == 2, f"两条独立冲红应各写一条反向流水，实际 {len(rows)} 条"
    # 撞号前提：两条在旧键的三个维度上完全同号
    assert {(r.source_type, r.source_id, r.product_id) for r in rows} == {
        ("sale_order_reversal", SALE_ORDER_ID, pid)}
    assert {(r.cause_source_type, r.cause_source_id) for r in rows} == {
        (EntityType.SALE_RETURN.value, RETURN_ID), (None, None)}
    assert _qty(db, pid) == Decimal("10"), "两次冲红都要回补库存（6 + 2 + 2）"


def test_采购红票冲红与整单取消不撞键(seeded_purchase):
    """同一机制在采购族：红票 id 恰等于采购单 id 时，红票冲红与整单取消必须各写一条。"""
    db, pid, eng = seeded_purchase
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "purchase_order", PURCHASE_ORDER_ID,
                operator="fixture-stock", source_id_override=COLLIDING_RED_INVOICE_ID,
                cause_source_type=EntityType.INVOICE.value,
                cause_source_id=RED_INVOICE_ID,
                move_date=_dt(3))
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "purchase_order", PURCHASE_ORDER_ID,
                operator="fixture-stock", move_date=_dt(3))
    db.flush()

    rows = _reversals(db, pid, "purchase_order_reversal")
    assert len(rows) == 2, f"两条独立冲红应各写一条反向流水，实际 {len(rows)} 条"
    assert {(r.cause_source_type, r.cause_source_id) for r in rows} == {
        (EntityType.INVOICE.value, RED_INVOICE_ID), (None, None)}
    assert _qty(db, pid) == Decimal("6"), "两次采购冲红都要扣减库存（10 - 2 - 2）"


def test_同参数重复冲红仍幂等(seeded):
    """幂等本该有的行为不能丢：同账本、同商品、同来源、同起因来源重复冲红只留一条。"""
    db, pid, eng = seeded
    for _ in range(2):
        eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                    operator="fixture-stock", source_id_override=COLLIDING_ID,
                    cause_source_type=EntityType.SALE_RETURN.value,
                    cause_source_id=RETURN_ID,
                    move_date=_dt(3))
    db.flush()

    rows = _reversals(db, pid, "sale_order_reversal")
    assert len(rows) == 1, f"重复冲红应被幂等拦下，实际 {len(rows)} 条"
    assert _qty(db, pid) == Decimal("8"), "只回补一次（6 + 2）"


def test_同参数重复冲红仍幂等_不传起因来源(seeded):
    """不传起因来源的现有调用方（整单取消形状）重复冲红同样只留一条。"""
    db, pid, eng = seeded
    for _ in range(2):
        eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                    operator="fixture-stock", move_date=_dt(3))
    db.flush()

    rows = _reversals(db, pid, "sale_order_reversal")
    assert len(rows) == 1, f"重复冲红应被幂等拦下，实际 {len(rows)} 条"


def test_跨账本同商品调用被拒绝(seeded):
    """账本维度不进幂等键的前提：跨账本同 product_id 的调用在幂等查询之前就被拒绝。

    Product.id 是主键、account_id 非空，一个商品只属于一个账本，所以「两个不同 account_id
    + 相同 product_id」构造不出两条冲红，幂等查询的账本维度不可达。
    """
    db, pid, eng = seeded
    ensure_default_account(db, account_id=OTHER_ACCOUNT_ID, name="另一个账本", code="idem-other")
    db.commit()
    moves_before = db.query(models.StockMove).count()

    with pytest.raises(BusinessError) as exc:
        eng.reverse(OTHER_ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                    operator="fixture-stock", source_id_override=COLLIDING_ID,
                    cause_source_type=EntityType.SALE_RETURN.value,
                    cause_source_id=RETURN_ID,
                    move_date=_dt(3))
    db.flush()

    assert exc.value.code == ErrorCode.PRODUCT_NOT_FOUND, exc.value.data
    assert db.query(models.StockMove).count() == moves_before, "被拒绝的调用留下了冲红流水"
