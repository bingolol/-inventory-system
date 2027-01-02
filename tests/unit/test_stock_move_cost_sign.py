"""#162 回归：StockMove.total_cost_l2 符号口径必须恒为金额绝对值

口径（bigboss 定稿，沿用 `_sale.py` 的引擎自述约定）：
`total_cost_l2` = 金额绝对值，方向唯一由 `quantity_l1` 符号表达，
即 `unit_cost_l2 == total_cost_l2 / |quantity_l1|`。

改前的真实分叉：`InventoryEngine.reverse()` 写"冲回出库"时把成本取负
（override 分支显式 `rev_cost = -rev_cost`，非 override 分支经
`orig_total_cost / orig_qty` 反算同样是负），于是同一列出现两种符号约定。
靠 `abs()` 自救的消费方（AS-03、balance_sheet）与不取 abs 的 case 派
消费方（crud.reports、business_readiness）读同一条流水会得出相反结论。

本文件同时锁死新约定：任何新建流水必须满足非负成本与单价反算式。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from services.report_statements import read_balance_sheet
from crud.reports import get_overview
from engine_inventory import InventoryEngine
from rules.runtime_checks import check_as03
from services.business_readiness import business_precheck
from tests.factories import ensure_default_account, make_product
from utils import Q2
from utils.price import line_amount_from

ACCOUNT_ID = 1


def _dt(day: int) -> datetime:
    return datetime(2026, 6, day)


def _rows(db):
    return db.query(models.StockMove).filter(
        models.StockMove.account_id == ACCOUNT_ID).order_by(models.StockMove.id).all()


def _assert_cost_sign_convention(db):
    """新约定锁死：成本恒为非负，单价 = 成本 / |数量|。

    乘形式（成本 = |数量| × 单价）等价于除形式，且不受 Q2 舍入尾差影响。
    """
    for move in _rows(db):
        assert move.total_cost_l2 >= 0, (
            f"流水 {move.id}({move.source_type}#{move.source_id}) 存了负成本 "
            f"{move.total_cost_l2}：方向只应由 quantity_l1 表达")
        assert line_amount_from(abs(move.quantity_l1), move.unit_cost_l2) == move.total_cost_l2, (
            f"流水 {move.id}({move.source_type}#{move.source_id}) 单价与成本反算不一致："
            f"unit_cost={move.unit_cost_l2} qty={move.quantity_l1} total={move.total_cost_l2}")


@pytest.fixture
def seeded(db):
    """建账本 + 商品，返回 (db, product_id, engine)。"""
    ensure_default_account(db, account_id=ACCOUNT_ID, name="符号口径测试", code="sign-test")
    product = make_product(db, ACCOUNT_ID, purchase_price=Decimal("100"))
    db.commit()
    return db, product.id, InventoryEngine(db)


@pytest.fixture
def mixed_ledger(seeded):
    """同一账本同时含采购退货（override 冲回入库）与销售红冲（override/非 override 冲回出库）。

    每步都由引擎自校验 AS-03，因此 Inventory.total_value_l4 恒等于 AS-03 求和，
    可直接当作"abs 派"三处消费方的共同基准 600.00。
    """
    db, pid, eng = seeded
    # 1) 采购入库 10 件 @100 → +10 / 1000
    eng.inbound(ACCOUNT_ID, pid, 10, Decimal("100"), "purchase_order", 9001,
                operator="fixture-stock", move_date=_dt(1))
    # 2) 销售出库 4 件 → -4 / 400
    eng.outbound(ACCOUNT_ID, pid, 4, "sale_order", 9002, operator="fixture-stock", move_date=_dt(2))
    # 3) 销售红冲 2 件（override，冲回出库）→ +2 / 200
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "sale_order", 9002,
                operator="fixture-stock", total_cost_override=Decimal("200"), move_date=_dt(3))
    # 4) 采购退货 1 件（override，冲回入库）→ -1 / 100
    eng.reverse(ACCOUNT_ID, pid, 1, Decimal("100"), "purchase_order", 9001,
                operator="fixture-stock", total_cost_override=Decimal("100"), move_date=_dt(4))
    # 5) 销售出库 2 件 → -2 / 200
    eng.outbound(ACCOUNT_ID, pid, 2, "sale_order", 9003, operator="fixture-stock", move_date=_dt(5))
    # 6) 销售红冲 1 件（无 override，冲回出库）→ +1 / 100
    eng.reverse(ACCOUNT_ID, pid, 1, Decimal("100"), "sale_order", 9003, operator="fixture-stock", move_date=_dt(6))
    # 7) 盘盈入库 3 件 → +3 / 300
    eng.inbound(ACCOUNT_ID, pid, 3, Decimal("100"), "inventory_adjustment", 777,
                operator="fixture-stock", move_date=_dt(7))
    # 8) 盘盈冲红（无 override，冲回入库）→ -3 / 300
    eng.reverse(ACCOUNT_ID, pid, 3, Decimal("100"), "inventory_adjustment", 777,
                operator="fixture-stock", move_date=_dt(8))
    # 9) 盘亏出库 2 件 → -2 / 200
    eng.outbound(ACCOUNT_ID, pid, 2, "inventory_adjustment", 888, operator="fixture-stock", move_date=_dt(9))
    # 10) 盘亏冲红（无 override，冲回出库）→ +2 / 200
    eng.reverse(ACCOUNT_ID, pid, 2, Decimal("100"), "inventory_adjustment", 888,
                 operator="fixture-stock", move_date=_dt(10))
    db.flush()
    return db, pid, eng


# ═══════════════════════════════════════════════════════════
# 新约定：成本恒为非负、方向唯一由数量符号表达
# ═══════════════════════════════════════════════════════════

def test_全部流水成本非负且单价可按数量反算(mixed_ledger):
    db, _pid, _eng = mixed_ledger
    rows = _rows(db)
    assert rows, "样本账本必须有库存流水，否则约定锁形同空转"
    for move in rows:
        assert move.total_cost_l2 >= 0, (
            f"StockMove#{move.id}（{move.source_type}#{move.source_id}）成本为负，"
            "方向应只由 quantity_l1 表达")
        assert move.unit_cost_l2 >= 0, f"StockMove#{move.id} 单价为负"
    _assert_cost_sign_convention(db)


def test_冲回出库的成本方向由数量表达(mixed_ledger):
    """销售红冲/盘亏冲红：quantity 为正、成本仍为正，读取方靠数量定号。"""
    db, _pid, _eng = mixed_ledger
    for source_type, source_id in (("sale_order_reversal", 9002),
                                   ("sale_order_reversal", 9003),
                                   ("inventory_adjustment_reversal", 888)):
        move = db.query(models.StockMove).filter(
            models.StockMove.source_type == source_type,
            models.StockMove.source_id == source_id).first()
        assert move is not None, f"缺少 {source_type}#{source_id} 流水"
        assert move.quantity_l1 > 0
        assert move.total_cost_l2 > 0, (
            f"{source_type}#{source_id} 成本为 {move.total_cost_l2}，"
            "与 abs 派消费方对同一条流水的结论相反")


# ═══════════════════════════════════════════════════════════
# 三处消费方对同一账本必须给出同一库存价值
# ═══════════════════════════════════════════════════════════

def test_AS03_与库存缓存一致(mixed_ledger):
    db, pid, _eng = mixed_ledger
    assert check_as03(db, {"product_id": pid}) == []
    inv = db.query(models.Inventory).filter(
        models.Inventory.product_id == pid).first()
    assert inv.total_value_l4 == Decimal("600.00")


def test_报表总览与资产负债表同AS03同数(mixed_ledger):
    """统计报表与 AS-03 同数；资产负债表只认总账，未过账时显式缺口。"""
    db, pid, _eng = mixed_ledger
    inv = db.query(models.Inventory).filter(
        models.Inventory.product_id == pid).first()
    as03_value = inv.total_value_l4

    bs = read_balance_sheet(db, ACCOUNT_ID, "2026-12-31")
    overview = get_overview(db, ACCOUNT_ID)

    # 存货流水没有对应总账分录时，BS 不拿 StockMove 顶替，而是落显式缺口。
    assert bs["inventory"] == 0
    assert any(gap["code"] == "inventory_ledger_missing" for gap in bs.get("_gaps", []))
    assert Decimal(str(overview.total_stock_value)).quantize(Q2) == as03_value, (
        "统计报表库存价值与 AS-03 求和不一致（crud.reports 的 case 未取 abs）")


def test_盘亏冲红后不应残留账面净额(mixed_ledger):
    """business_readiness 的净额判定：调整+其冲红应互相抵消为 0。"""
    db, _pid, _eng = mixed_ledger
    db.add(models.OperationLog(
        account_id=ACCOUNT_ID, operation="adjust", entity_type="inventory",
        entity_id=_pid, detail="测试库存调整 888", operator="user",
        business_source={"status": "posted", "id": 888, "date": "2026-06-09"}))
    db.flush()

    issues = [i for i in business_precheck(db, ACCOUNT_ID, date(2026, 6, 30))
              if i["code"] == "suspicious_source"]
    assert issues == [], f"盘亏调整已全额冲红，净额应为 0，实际报出：{issues}"


# ═══════════════════════════════════════════════════════════
# 正常流水（无冲红）数值不变
# ═══════════════════════════════════════════════════════════

def test_正常流水三处数值不变(seeded):
    """无冲红账本：改动前后逐条数值一致，锁死不误伤正常场景。"""
    db, pid, eng = seeded
    eng.inbound(ACCOUNT_ID, pid, 10, Decimal("100"), "purchase_order", 9101,
                operator="fixture-stock", move_date=_dt(1))
    eng.outbound(ACCOUNT_ID, pid, 4, "sale_order", 9102, operator="fixture-stock", move_date=_dt(2))
    db.flush()

    moves = _rows(db)
    assert [(str(m.quantity_l1), str(m.unit_cost_l2), str(m.total_cost_l2))
            for m in moves] == [
        ("10", "100.000000", "1000.00"),
        ("-4", "100.000000", "400.00"),
    ]
    _assert_cost_sign_convention(db)

    inv = db.query(models.Inventory).filter(
        models.Inventory.product_id == pid).first()
    assert (str(inv.quantity_l4), str(inv.total_value_l4)) == ("6", "600.00")
    assert check_as03(db, {"product_id": pid}) == []
    bs = read_balance_sheet(db, ACCOUNT_ID, "2026-12-31")
    assert bs["inventory"] == 0
    assert any(gap["code"] == "inventory_ledger_missing" for gap in bs.get("_gaps", []))
    assert Decimal(str(get_overview(db, ACCOUNT_ID).total_stock_value)).quantize(Q2) == Decimal("600.00")


# ═══════════════════════════════════════════════════════════
# 零数量带符号流水（GT-D07 补票增值）：SQL 聚合与 accessor 对账
# ═══════════════════════════════════════════════════════════

def test_零数量带符号流水三处同数(seeded):
    """round1 审查 S1 回归：adjust_value 的 qty=0 带符号流水是定号约定的唯一例外形状。

    修复前 crud.reports 与 business_readiness 的 SQL CASE 对 qty==0 落反号分支，
    +100 补票增值被记成 −100：同一份数据 get_overview 给 850、accessor/L4 缓存给 1050。
    三处（get_overview SQL / stock_components accessor / Inventory.total_value_l4）
    对同一批流水必须同数。
    """
    db, pid, eng = seeded
    eng.inbound(ACCOUNT_ID, pid, 10, Decimal("100"), "purchase_order", 9201,
                operator="fixture-stock", move_date=_dt(1))
    # 补票增值（GT-D07 小规模形状：发票 1100 > 采购 1000）→ qty=0、成本 +100
    eng.adjust_value(ACCOUNT_ID, pid, Decimal("100"), "purchase_invoice_supplement",
                     9202, operator="fixture-stock", move_date=_dt(2))
    # 第二张票 950 < 1000 → 冲减 50 → qty=0、成本 −50
    eng.adjust_value(ACCOUNT_ID, pid, Decimal("-50"), "purchase_invoice_supplement",
                     9203, operator="fixture-stock", move_date=_dt(3))
    db.flush()

    zero_moves = [m for m in _rows(db) if m.quantity_l1 == 0]
    assert [(str(m.quantity_l1), str(m.total_cost_l2)) for m in zero_moves] == [
        ("0", "100.00"), ("0", "-50.00")]

    # accessor（唯一 L2 聚合实现）：零数量按带符号成本参与聚合
    from domain.stock_valuation import stock_components
    aggregates, _ = stock_components(_rows(db))
    assert aggregates[pid] == (Decimal("10"), Decimal("1050.00"))

    # L4 缓存（引擎维护）
    inv = db.query(models.Inventory).filter(
        models.Inventory.product_id == pid).first()
    assert inv.total_value_l4 == Decimal("1050.00")

    # get_overview SQL 第二实现：必须与 accessor 同数（修复前 850）
    overview = get_overview(db, ACCOUNT_ID)
    assert Decimal(str(overview.total_stock_value)).quantize(Q2) == Decimal("1050.00"), (
        "get_overview 的 SQL 聚合对 qty=0 带符号流水的定号与 accessor 不一致")


def test_审计净额判定零数量调整按带符号口径(seeded):
    """round1 审查 S1 的 business_readiness 面：可疑测试来源净额判定用同一 SQL 口径。

    构造 verify round1 的假想形状（inventory_adjustment 来源 + qty=0 +100）：
    净额应为 +100.00（该来源确有账面净额，须报出），修复前报 −100.00。
    """
    db, pid, eng = seeded
    eng.inbound(ACCOUNT_ID, pid, 10, Decimal("100"), "purchase_order", 9301,
                operator="fixture-stock", move_date=_dt(1))
    eng.adjust_value(ACCOUNT_ID, pid, Decimal("100"), "inventory_adjustment",
                     9302, operator="fixture-stock", move_date=_dt(2))
    db.add(models.OperationLog(
        account_id=ACCOUNT_ID, operation="adjust", entity_type="inventory",
        entity_id=pid, detail="测试库存价值调整 9302", operator="user",
        business_source={"status": "posted", "id": 9302, "date": "2026-06-02"}))
    db.flush()

    suspicious = [i for i in business_precheck(db, ACCOUNT_ID, date(2026, 6, 30))
                  if i["code"] == "suspicious_source" and i.get("amount") is not None]
    assert len(suspicious) == 1, f"应恰好报出 9302 一个可疑来源，实际：{suspicious}"
    assert Decimal(suspicious[0]["amount"]) == Decimal("100.00"), (
        "business_readiness 的 SQL 定号对 qty=0 带符号流水与 accessor 不一致")
