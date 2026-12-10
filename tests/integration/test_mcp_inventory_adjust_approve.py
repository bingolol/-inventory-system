"""MCP 侧补齐库存调整与盘盈盘亏审批转销（此前只有 HTTP 能做）。

判据落在「与 HTTP 同一个业务入口」上：两个工具只做入参转换与结果整形，业务写入
一律走 AdjustInventory / ApproveInventoryAdjustment 命令（与 routers/inventory.py
同一个命令入口），不另写一套业务逻辑；会话、事务与写权限由 tool_dispatcher 提供。
"""
import uuid
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType


@pytest.fixture
def mcp(client, fresh_tables, db):
    """选中默认账本，返回 (tools 模块, 集成层 db 会话)。

    fresh_tables 让每个用例从干净账本开始：本模块多处断言 1901/6601 的借贷净额，
    类级重置会让同类的后一个用例叠上前一个用例的凭证。
    """
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _key(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _supplier_id(tools, name):
    return tools.add_supplier({"name": name})["supplier"]["id"]


def _product_id(tools, sku, name="MCP库存调整验证商品"):
    return tools.add_product({
        "name": name, "sku": sku, "category": "商品", "unit": "个",
        "track_inventory": True,
    })["product"]["id"]


def _stocked_product(tools, supplier_id, product_id, quantity=10, prefix="mcp-adjust-stock"):
    """无票采购入库：给实物商品建立账面成本（盘亏必须按 average_cost 结转）。"""
    tools.create_no_invoice_purchase({
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": "100.00"}],
        "idempotency_key": _key(prefix),
    })


def _net(db, code):
    """当前账本某科目的（借方合计, 贷方合计）。"""
    from finance_integration import get_or_create_ledger_id

    ledger_id = get_or_create_ledger_id(db, get_account_id())
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).all()
    debit = sum((Decimal(str(row[0] or 0)) for row in rows), Decimal("0"))
    credit = sum((Decimal(str(row[1] or 0)) for row in rows), Decimal("0"))
    return debit, credit


def _move_types(db):
    from finance_integration import get_or_create_ledger_id

    ledger_id = get_or_create_ledger_id(db, get_account_id())
    return [move.move_type for move in db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id).all()]


def _inventory_quantity(db, product_id):
    row = db.query(models.Inventory).filter(
        models.Inventory.product_id == product_id).first()
    return None if row is None else row.quantity_l4


class Test工具契约登记:
    def test_两个工具同时登记在模板与处理器里(self, mcp):
        """缺任一处就不会被 tools/list 暴露。"""
        tools, _ = mcp
        names = [template["name"] for template in tools.TOOL_TEMPLATES]
        for name in ("adjust_inventory", "approve_inventory_adjustment"):
            assert name in names
            assert name in tools.TOOL_HANDLERS

    def test_契约从后端模型派生且合法值取命令层真相源(self, mcp):
        """合法值不许在工具里另抄一份；product_id 是 HTTP 路径参数，必须单列进契约。"""
        tools, _ = mcp
        from account_codes import GAIN_ACCOUNT_CODES
        from commands.product_commands import GAIN_DISPOSITION, LOSS_DISPOSITION_ACCOUNTS

        adjust = next(t for t in tools.TOOL_TEMPLATES
                      if t["name"] == "adjust_inventory")["inputSchema"]
        approve = next(t for t in tools.TOOL_TEMPLATES
                       if t["name"] == "approve_inventory_adjustment")["inputSchema"]

        assert set(adjust["required"]) == {"product_id", "quantity", "reason"}
        assert set(approve["required"]) == {"product_id", "adj_id", "disposition", "approve_date"}
        assert adjust["additionalProperties"] is False
        assert approve["additionalProperties"] is False

        expected = [*LOSS_DISPOSITION_ACCOUNTS, GAIN_DISPOSITION]
        assert approve["properties"]["disposition"]["enum"] == expected
        # 调整侧 disposition 可空（Optional），enum 落在 anyOf 的字符串分支
        string_branch = next(branch for branch in adjust["properties"]["disposition"]["anyOf"]
                             if branch.get("type") == "string")
        assert string_branch["enum"] == expected
        assert approve["properties"]["gain_account_code"]["enum"] == list(GAIN_ACCOUNT_CODES)


class Test盘亏调整挂1901后审批转销:
    def test_默认只挂1901审批后转销(self, mcp):
        """完整链路：调整 → 1901 待处理财产损溢 → 审批转销到 6601。"""
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP库存盘亏供应商")
        product_id = _product_id(tools, _key("MCP-ADJ-LOSS"))
        _stocked_product(tools, supplier_id, product_id, quantity=10)
        db.expire_all()
        assert _inventory_quantity(db, product_id) == 10

        adjusted = tools.adjust_inventory({
            "product_id": product_id, "quantity": 8,
            "adjust_date": "2026-06-15", "reason": "盘亏",
        })
        assert adjusted["ok"] is True
        assert adjusted["adjustment_id"] is not None
        assert adjusted["inventory"]["quantity"] == 8

        db.expire_all()
        assert _inventory_quantity(db, product_id) == 8
        # 过渡凭证：1901 借 200（盘亏 2 件 × 账面平均成本 100），未审批不进损益
        assert _net(db, "1901") == (Decimal("200.00"), Decimal("0.00"))
        assert _net(db, "6601") == (Decimal("0"), Decimal("0"))
        types = _move_types(db)
        assert EntityType.INVENTORY_LOSS.value in types
        assert EntityType.INVENTORY_LOSS_APPROVED.value not in types

        approved = tools.approve_inventory_adjustment({
            "product_id": product_id, "adj_id": adjusted["adjustment_id"],
            "disposition": "management", "approve_date": "2026-06-30",
        })
        assert approved["ok"] is True
        assert approved["result"]["direction"] == "loss"
        assert Decimal(str(approved["result"]["amount"])) == Decimal("200.00")

        db.expire_all()
        # 1901 一借一贷结平，损益落到 6601；审批不改库存数量
        assert _net(db, "1901") == (Decimal("200.00"), Decimal("200.00"))
        assert _net(db, "6601") == (Decimal("200.00"), Decimal("0.00"))
        assert EntityType.INVENTORY_LOSS_APPROVED.value in _move_types(db)
        assert _inventory_quantity(db, product_id) == 8

    def test_重复审批被拒(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP库存重复审批供应商")
        product_id = _product_id(tools, _key("MCP-ADJ-TWICE"))
        _stocked_product(tools, supplier_id, product_id, quantity=10)
        adjusted = tools.adjust_inventory({
            "product_id": product_id, "quantity": 9,
            "adjust_date": "2026-06-15", "reason": "盘亏",
        })
        arguments = {
            "product_id": product_id, "adj_id": adjusted["adjustment_id"],
            "disposition": "management", "approve_date": "2026-06-30",
        }
        tools.approve_inventory_adjustment(arguments)

        with pytest.raises(BusinessError) as caught:
            tools.approve_inventory_adjustment(arguments)
        assert caught.value.code is ErrorCode.INVENTORY_ADJUSTMENT_ALREADY_APPROVED

    def test_处置方式与调整方向不符被拒(self, mcp):
        """盘盈只能用 gain；方向不符由命令层拒绝，不落转销凭证。"""
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP库存方向不符供应商")
        product_id = _product_id(tools, _key("MCP-ADJ-DIR"))
        _stocked_product(tools, supplier_id, product_id, quantity=10)
        adjusted = tools.adjust_inventory({
            "product_id": product_id, "quantity": 12,
            "adjust_date": "2026-06-15", "reason": "盘盈",
        })

        with pytest.raises(BusinessError) as caught:
            tools.approve_inventory_adjustment({
                "product_id": product_id, "adj_id": adjusted["adjustment_id"],
                "disposition": "management", "approve_date": "2026-06-30",
            })
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        db.expire_all()
        assert EntityType.INVENTORY_GAIN_APPROVED.value not in _move_types(db)


class Test盘盈与同步转销:
    def test_approved为真时同一事务完成过渡与转销(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP库存同步转销供应商")
        product_id = _product_id(tools, _key("MCP-ADJ-SYNC"))
        _stocked_product(tools, supplier_id, product_id, quantity=10)

        adjusted = tools.adjust_inventory({
            "product_id": product_id, "quantity": 12,
            "adjust_date": "2026-06-15", "reason": "盘盈", "approved": True,
        })
        assert adjusted["ok"] is True

        db.expire_all()
        assert _inventory_quantity(db, product_id) == 12
        # 过渡与转销都在：1901 一贷一借结平，盘盈默认冲减 6601
        assert _net(db, "1901") == (Decimal("200.00"), Decimal("200.00"))
        assert _net(db, "6601") == (Decimal("0.00"), Decimal("200.00"))
        types = _move_types(db)
        assert EntityType.INVENTORY_GAIN.value in types
        assert EntityType.INVENTORY_GAIN_APPROVED.value in types

    def test_盘盈审批可指定营业外收入(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP库存盘盈6301供应商")
        product_id = _product_id(tools, _key("MCP-ADJ-GAIN"))
        _stocked_product(tools, supplier_id, product_id, quantity=10)
        adjusted = tools.adjust_inventory({
            "product_id": product_id, "quantity": 12,
            "adjust_date": "2026-06-15", "reason": "盘盈",
        })
        approved = tools.approve_inventory_adjustment({
            "product_id": product_id, "adj_id": adjusted["adjustment_id"],
            "disposition": "gain", "approve_date": "2026-06-30",
            "gain_account_code": "6301",
        })
        assert approved["result"]["direction"] == "gain"

        db.expire_all()
        assert _net(db, "6301") == (Decimal("0.00"), Decimal("200.00"))
        assert _net(db, "1901") == (Decimal("200.00"), Decimal("200.00"))


class Test拒绝路径:
    def test_缺商品ID与非法处置方式明确拒绝(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP库存缺参供应商")
        product_id = _product_id(tools, _key("MCP-ADJ-MISSING"))
        _stocked_product(tools, supplier_id, product_id, quantity=10)

        with pytest.raises(BusinessError) as no_product:
            tools.adjust_inventory({"quantity": 8, "adjust_date": "2026-06-15",
                                    "reason": "盘亏"})
        assert no_product.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING

        with pytest.raises(BusinessError) as bad_product:
            tools.adjust_inventory({"product_id": "1", "quantity": 8,
                                    "adjust_date": "2026-06-15", "reason": "盘亏"})
        assert bad_product.value.code is ErrorCode.VALIDATION_ERROR

        with pytest.raises(BusinessError) as bad_disposition:
            tools.approve_inventory_adjustment({
                "product_id": product_id, "adj_id": 1,
                "disposition": "not-a-disposition", "approve_date": "2026-06-30",
            })
        assert bad_disposition.value.code is ErrorCode.VALIDATION_ERROR

        db.expire_all()
        # 拒绝路径不写库存
        assert _inventory_quantity(db, product_id) == 10
