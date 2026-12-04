"""#340 基座：StockMove 冲红起因来源两列与 reverse() 写入

冲红流水要能回答「本次冲红是哪张单据触发的」。`source_type` / `source_id` 不能拿来记
这件事：它们同时是 `reverse()` 查冲红基准的键（`engine_inventory.py` 用
`(source_type, source_id, product_id)` 找原始流水，找不到即抛错），且写入的是派生的
`f"{source_type}_reversal"`；`reversed_qty_map` 与 `services/return_allocation.py`
两个读取方硬编码依赖这个族。`ref_source_id` 也已被「原始单据ID」占用，3 个生产读取方
与多处断言钉住。所以起因来源另开一对列，与现有三列互不干扰。

本文件钉三件事：
1. 传 `cause_source_type` / `cause_source_id` 时，两列等于传入值；
2. 不传时（现有全部调用方）两列为 None，且 `source_type` / `source_id` /
   `ref_source_id` 逐字段等于改动前的字面值；
3. 传与不传两条路径，除两列新字段外其余字段逐字段相同——新列是纯增量。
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
SALE_ORDER_ID = 5001
#: 部分退货形状的 source_id_override（现网是 int(time.time()*1000)，这里取定值便于钉死）
RETURN_ID = 777001
CAUSE_TYPE = EntityType.SALE_RETURN.value
CAUSE_ID = 42

#: reverse() 写出的现有来源三列，改动前的字面值（向后兼容硬证据）
OVERRIDE_SHAPE = ("sale_order_reversal", RETURN_ID, SALE_ORDER_ID)
CANCEL_SHAPE = ("sale_order_reversal", SALE_ORDER_ID, None)


def _dt(day: int) -> datetime:
    return datetime(2026, 6, day)


def _source_triple(move: models.StockMove) -> tuple:
    """现有来源三列：写入的 source_type（即派生的 rev_source_type）、source_id、ref_source_id。"""
    return (move.source_type, move.source_id, move.ref_source_id)


def _comparable(move: models.StockMove) -> dict:
    """除 product_id / id / created_at 外的全部列，用于跨路径逐字段对比。"""
    return {
        "account_id": move.account_id,
        "quantity_l1": move.quantity_l1,
        "unit_cost_l2": move.unit_cost_l2,
        "total_cost_l2": move.total_cost_l2,
        "source_type": move.source_type,
        "source_id": move.source_id,
        "ref_source_id": move.ref_source_id,
        "move_date_l1": move.move_date_l1,
    }


def _reversal(db, pid: int) -> models.StockMove:
    rows = db.query(models.StockMove).filter(
        models.StockMove.product_id == pid,
        models.StockMove.source_type == "sale_order_reversal",
    ).all()
    assert len(rows) == 1, f"商品 {pid} 应恰好有一条冲红流水，实际 {len(rows)} 条"
    return rows[0]


def _assert_cause_pair(move: models.StockMove) -> None:
    """红线：来源引用的类型与标识必须成对——同在或同不在。

    「有类型、无标识」与「有标识、无类型」都是缺陷：本片存在的理由就是让冲红起因
    可回查，单边写入等于给出一条查不回原表的假引用。
    """
    has_type = move.cause_source_type is not None
    has_id = move.cause_source_id is not None
    assert has_type == has_id, (
        f"冲红流水 {move.id} 的起因来源不成对："
        f"cause_source_type={move.cause_source_type!r}，"
        f"cause_source_id={move.cause_source_id!r}；类型与标识必须同在或同不在")


def _seed_sale_outbound(eng, pid: int) -> None:
    """建一条采购入库 + 一条销售出库，给 reverse() 备好冲红基准与库存缓存行。"""
    eng.inbound(ACCOUNT_ID, pid, 10, Decimal("100"), "purchase_order", 9001,
                move_date=_dt(1))
    eng.outbound(ACCOUNT_ID, pid, 4, "sale_order", SALE_ORDER_ID, move_date=_dt(2))


@pytest.fixture
def seeded(db):
    """建账本 + 两个商品（同一 source_id 各自一条出库，供跨路径对比），返回 (db, pid_a, pid_b, engine)。"""
    ensure_default_account(db, account_id=ACCOUNT_ID, name="起因来源测试", code="cause-test")
    with_cause = make_product(db, ACCOUNT_ID, purchase_price=Decimal("100"))
    without_cause = make_product(db, ACCOUNT_ID, purchase_price=Decimal("100"))
    db.commit()
    eng = InventoryEngine(db)
    _seed_sale_outbound(eng, with_cause.id)
    _seed_sale_outbound(eng, without_cause.id)
    db.flush()
    return db, with_cause.id, without_cause.id, eng


# ═══════════════════════════════════════════════════════════
# 1. 传起因来源：两列等于传入值
# ═══════════════════════════════════════════════════════════

def test_传起因来源时两列等于传入值(seeded):
    db, pid, _other, eng = seeded
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID,
                cause_source_type=CAUSE_TYPE,
                cause_source_id=CAUSE_ID,
                move_date=_dt(3))
    db.flush()

    rev = _reversal(db, pid)
    assert rev.cause_source_type == CAUSE_TYPE == "sale_return"
    assert rev.cause_source_id == CAUSE_ID
    _assert_cause_pair(rev)
    # 现有三列不受影响
    assert _source_triple(rev) == OVERRIDE_SHAPE


def test_传起因来源不扰动冲红基准查找与成本(seeded):
    """新参数只进新列：冲红基准仍按 (source_type, source_id) 找到原始流水，成本口径不变。"""
    db, pid, _other, eng = seeded
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID,
                cause_source_type=CAUSE_TYPE,
                cause_source_id=CAUSE_ID,
                move_date=_dt(3))
    db.flush()

    rev = _reversal(db, pid)
    assert rev.quantity_l1 == 2, "销售出库的冲红方向为正（数量符号表达方向）"
    assert rev.unit_cost_l2 == Decimal("100.000000")
    assert rev.total_cost_l2 == Decimal("200.00")


# ═══════════════════════════════════════════════════════════
# 2. 不传起因来源（现有全部调用方）：两列为空 + 现有字段逐字段不变
# ═══════════════════════════════════════════════════════════

def test_不传起因来源时两列为空_部分退货形状(seeded):
    db, _other, pid, eng = seeded
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID, move_date=_dt(3))
    db.flush()

    rev = _reversal(db, pid)
    assert rev.cause_source_type is None, "未传起因来源时不得编一个值"
    assert rev.cause_source_id is None
    _assert_cause_pair(rev)
    assert _source_triple(rev) == OVERRIDE_SHAPE


def test_不传起因来源时两列为空_整单取消形状(seeded):
    """整单取消不传 source_id_override：ref_source_id 保持 None，source_id 仍是原单 ID。"""
    db, _other, pid, eng = seeded
    eng.reverse(ACCOUNT_ID, pid, 4, Decimal("100"), "sale_order", SALE_ORDER_ID,
                move_date=_dt(3))
    db.flush()

    rev = _reversal(db, pid)
    assert rev.cause_source_type is None
    assert rev.cause_source_id is None
    _assert_cause_pair(rev)
    assert _source_triple(rev) == CANCEL_SHAPE


# ═══════════════════════════════════════════════════════════
# 3. 传与不传：除两列新字段外逐字段相同（纯增量）
# ═══════════════════════════════════════════════════════════

def test_传与不传时现有字段逐字段一致(seeded):
    """两个商品走同一 source_id 与同一 override：只有起因两列不同，其余逐字段相同。"""
    db, pid_with, pid_without, eng = seeded
    eng.reverse(ACCOUNT_ID, pid_with, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID,
                cause_source_type=CAUSE_TYPE,
                cause_source_id=CAUSE_ID,
                move_date=_dt(3))
    eng.reverse(ACCOUNT_ID, pid_without, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID,
                move_date=_dt(3))
    db.flush()

    with_cause = _reversal(db, pid_with)
    without_cause = _reversal(db, pid_without)

    assert _comparable(with_cause) == _comparable(without_cause), (
        "传起因来源改动了现有字段：新列必须是纯增量")
    assert (with_cause.cause_source_type, with_cause.cause_source_id) == (CAUSE_TYPE, CAUSE_ID)
    assert (without_cause.cause_source_type, without_cause.cause_source_id) == (None, None)


# ═══════════════════════════════════════════════════════════
# 4. 成对不变量：起因来源的类型与标识同在或同不在
# ═══════════════════════════════════════════════════════════

def test_起因来源两列必须同在或同不在(seeded):
    """本片存在的理由：起因来源的类型与标识必须成对，任一侧单独存在都是假引用。

    断言落在写出的每一行上，所以写入处漏掉任一列（只写 type 或只写 id）都会让这条
    用例变红。覆盖两种合法调用形状（都传 / 都不传）。

    口径边界：本用例钉的是「写出的一行里两列成对」，不是「reverse() 拒绝单边传入」——
    调用方只传一个参数时引擎目前照写不误，是否加校验属另一项决定。
    """
    db, pid_with, pid_without, eng = seeded
    eng.reverse(ACCOUNT_ID, pid_with, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID,
                cause_source_type=CAUSE_TYPE,
                cause_source_id=CAUSE_ID,
                move_date=_dt(3))
    eng.reverse(ACCOUNT_ID, pid_without, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID,
                move_date=_dt(3))
    db.flush()

    rows = db.query(models.StockMove).filter(
        models.StockMove.source_type == "sale_order_reversal").all()
    assert len(rows) == 2, f"应写出两条冲红流水，实际 {len(rows)} 条"
    for row in rows:
        _assert_cause_pair(row)


# ═══════════════════════════════════════════════════════════
# 5. 单边传入被运行时校验拒绝
# ═══════════════════════════════════════════════════════════

@pytest.mark.parametrize("half_kwargs,provided,missing", [
    ({"cause_source_type": CAUSE_TYPE}, "cause_source_type", "cause_source_id"),
    ({"cause_source_id": CAUSE_ID}, "cause_source_id", "cause_source_type"),
])
def test_单边传入起因来源被拒绝(seeded, half_kwargs, provided, missing):
    """只传类型或只传标识都抛 VALIDATION_ERROR，且点名是哪一侧单边。"""
    db, pid, _other, eng = seeded
    with pytest.raises(BusinessError) as exc:
        eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                    source_id_override=RETURN_ID, move_date=_dt(3), **half_kwargs)

    assert exc.value.code == ErrorCode.VALIDATION_ERROR, exc.value.data
    assert exc.value.data["provided"] == provided
    assert exc.value.data["missing"] == missing
    assert provided in exc.value.data["details"] and missing in exc.value.data["details"]


def test_单边传入时不留半成品(seeded):
    """校验早于任何查库与写入：拒绝后不得留下冲红流水，库存缓存也不得变动。"""
    db, pid, _other, eng = seeded
    inv = db.query(models.Inventory).filter(models.Inventory.product_id == pid).one()
    qty_before, value_before = inv.quantity_l4, inv.total_value_l4
    moves_before = db.query(models.StockMove).count()

    for half_kwargs in ({"cause_source_type": CAUSE_TYPE}, {"cause_source_id": CAUSE_ID}):
        with pytest.raises(BusinessError):
            eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                        source_id_override=RETURN_ID, move_date=_dt(3), **half_kwargs)
    db.flush()

    assert db.query(models.StockMove).count() == moves_before, "被拒绝的调用留下了冲红流水"
    assert (inv.quantity_l4, inv.total_value_l4) == (qty_before, value_before)


def test_成对传入与都不传都不抛(seeded):
    """校验只拦单边：两种合法形状必须照常写入。"""
    db, pid_with, pid_without, eng = seeded
    eng.reverse(ACCOUNT_ID, pid_with, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID,
                cause_source_type=CAUSE_TYPE, cause_source_id=CAUSE_ID,
                move_date=_dt(3))
    eng.reverse(ACCOUNT_ID, pid_without, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                source_id_override=RETURN_ID, move_date=_dt(3))
    db.flush()

    assert _reversal(db, pid_with).cause_source_id == CAUSE_ID
    assert _reversal(db, pid_without).cause_source_id is None


# ═══════════════════════════════════════════════════════════
# 6. 幂等与冲红基准不受新参数影响
# ═══════════════════════════════════════════════════════════

def test_同参数重复冲红仍幂等(seeded):
    """幂等键是 (rev_source_type, actual_sid, product_id)：起因来源不参与，不改变幂等行为。"""
    db, pid, _other, eng = seeded
    for _ in range(2):
        eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", SALE_ORDER_ID,
                    source_id_override=RETURN_ID,
                    cause_source_type=CAUSE_TYPE,
                    cause_source_id=CAUSE_ID,
                    move_date=_dt(3))
    db.flush()

    rows = db.query(models.StockMove).filter(
        models.StockMove.product_id == pid,
        models.StockMove.source_type == "sale_order_reversal",
    ).all()
    assert len(rows) == 1, "重复冲红应被幂等拦下，只留一条反向流水"
