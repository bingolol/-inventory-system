"""MCP 侧补齐主数据与单据更新、可删项删除、固定资产更新/折旧/处置。

判据落在「与 HTTP 同一个业务入口」：十二个工具只做入参转换与结果整形，业务写入走
commands.product_commands / partner_commands / cash_commands / personal_commands /
fixed_asset_commands 与 crud.update_fixed_asset（与 routers 下同名路由同一批入口），
会话、事务与写权限由 tool_dispatcher 提供。

禁止物理删除的四类（采购单/销售单/发票/固定资产）**不提供** delete 工具：
它们的正解是 cancel / return / reverse / dispose，已有对应工具。
全部使用虚构数据与测试独立库，不触真实账本。
"""
import uuid
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id

NEW_TOOLS = (
    "update_product",
    "update_supplier",
    "update_customer",
    "update_expense",
    "delete_product",
    "delete_supplier",
    "delete_customer",
    "delete_expense",
    "delete_personal_txn",
    "update_fixed_asset",
    "depreciate_fixed_asset",
    "dispose_fixed_asset",
)

# 这四个在 HTTP 侧就是「禁止物理删除，请走取消/冲红/处置」，MCP 不提供 delete
FORBIDDEN_DELETES = (
    "delete_purchase_order",
    "delete_sale_order",
    "delete_invoice",
    "delete_fixed_asset",
)


@pytest.fixture
def mcp(client, fresh_tables, db):
    """选中默认账本，返回 (tools 模块, 集成层 db 会话)。"""
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _product(tools, track_inventory=True):
    return tools.add_product({
        "name": f"虚构2h商品-{uuid.uuid4().hex[:6]}",
        "sku": f"2h-{uuid.uuid4().hex[:8]}",
        "category": "商品", "unit": "个",
        "track_inventory": track_inventory,
    })["product"]["id"]


class Test工具契约登记:
    def test_十二个工具登记且禁删四类不提供(self, mcp):
        """缺任一处就不会被 tools/list 暴露；禁删的四类不得出现 delete 工具。"""
        tools, _ = mcp
        missing = assert_tools_registered(tools, NEW_TOOLS)
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

        names = {t["name"] for t in tools.TOOL_TEMPLATES}
        for forbidden in FORBIDDEN_DELETES:
            assert forbidden not in names, (
                f"{forbidden} 不该存在：HTTP 侧已禁止物理删除，正解是取消/冲红/处置")

    def test_参数从后端模型派生(self, mcp):
        """参数面来自后端输入模型；路径参数单列；禁自造字段。"""
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}

        product = templates["update_product"]["inputSchema"]
        assert product["required"] == ["product_id"]
        assert product["additionalProperties"] is False

        expense = templates["update_expense"]["inputSchema"]
        # 只有说明与图片可改：进凭证的字段不得出现在参数面；dry_run 是统一的预演信封字段
        assert set(expense["properties"]) == {"expense_id", "description", "image_url", "dry_run"}
        assert "dry_run" not in expense.get("required", [])

        dispose = templates["dispose_fixed_asset"]["inputSchema"]
        assert set(dispose["required"]) == {"asset_id", "disposal_price", "disposal_date"}


class Test主数据更新与删除:
    def test_更新商品只改传入字段(self, mcp):
        """未传的字段沿用原值，不被清空。"""
        tools, db = mcp
        product_id = _product(tools)

        tools.update_product({"product_id": product_id, "sale_price": "88.00"})

        db.expire_all()
        row = db.query(models.Product).filter(models.Product.id == product_id).first()
        assert row is not None
        assert Decimal(str(row.sale_price_l3)) == Decimal("88.00")
        assert row.unit, "未传的 unit 必须沿用原值，不能被清空"

    def test_更新供应商与客户(self, mcp):
        tools, db = mcp
        supplier_id = tools.add_supplier({"name": f"虚构2h供应商-{uuid.uuid4().hex[:6]}"})["supplier"]["id"]
        customer_id = tools.add_customer({"name": f"虚构2h客户-{uuid.uuid4().hex[:6]}"})["customer"]["id"]

        tools.update_supplier({"supplier_id": supplier_id, "phone": "010-00000000"})
        tools.update_customer({"customer_id": customer_id, "contact": "虚构联系人"})

        db.expire_all()
        supplier = db.query(models.Supplier).filter(models.Supplier.id == supplier_id).first()
        customer = db.query(models.Customer).filter(models.Customer.id == customer_id).first()
        assert supplier.phone == "010-00000000"
        assert customer.contact == "虚构联系人"

    def test_删除商品后查不到(self, mcp):
        tools, db = mcp
        product_id = _product(tools, track_inventory=False)

        deleted = tools.delete_product({"product_id": product_id})
        assert deleted["ok"] is True, deleted

        db.expire_all()
        assert db.query(models.Product).filter(
            models.Product.id == product_id).first() is None

    def test_删除不存在的商品明确拒绝(self, mcp):
        """不存在的 ID 必须报未找到，不能静默成功。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as not_found:
            tools.delete_product({"product_id": 999999})
        assert not_found.value.code == ErrorCode.PRODUCT_NOT_FOUND


class Test删除个人流水预演:
    def test_预演不删记录(self, mcp):
        tools, db = mcp
        created = tools.create_personal_txn({
            "type": "expense", "amount": "120.00", "date": "2026-06-19",
            "category": "餐饮", "description": "虚构：预演删除",
        })
        tx_id = created["result"]["id"]

        preview = tools.delete_personal_txn({"tx_id": tx_id, "dry_run": True})
        assert preview["dry_run"] is True and preview["tx_id"] == tx_id
        assert "result" not in preview

        db.expire_all()
        assert db.query(models.PersonalTransaction).filter(
            models.PersonalTransaction.id == tx_id).first() is not None, "预演不得删除"


class Test已入账费用只读:
    def test_只改说明也被拒(self, mcp):
        tools, db = mcp
        created = tools.create_expense({
            "category": "办公用品", "functional_category": "管理费用",
            "amount": "50.00", "expense_date": "2026-06-20",
            "payment_method": "company", "payment_status": "unpaid",
            "description": "虚构：原说明",
        })
        expense_id = created["result"]["entity_id"]

        with pytest.raises(BusinessError) as blocked:
            tools.update_expense({
                "expense_id": expense_id, "description": "虚构：改后的说明",
            })
        assert blocked.value.code == ErrorCode.READONLY_DATA

        db.expire_all()
        row = db.query(models.Expense).filter(models.Expense.id == expense_id).first()
        assert row.description == "虚构：原说明"

    def test_改金额被拒绝(self, mcp):
        """金额已进凭证，原地改会让台账与总账分家：必须拒绝。"""
        tools, _ = mcp
        created = tools.create_expense({
            "category": "办公用品", "functional_category": "管理费用",
            "amount": "50.00", "expense_date": "2026-06-21",
            "payment_method": "company", "payment_status": "unpaid",
            "description": "虚构：金额不可改",
        })
        expense_id = created["result"]["entity_id"]

        with pytest.raises(BusinessError) as blocked:
            tools.update_expense({"expense_id": expense_id, "amount": "999.00"})
        # 契约层 extra=forbid 直接拒绝未知字段
        assert blocked.value.code == ErrorCode.VALIDATION_ERROR

    def test_全量回传改说明被拒(self, mcp):
        """网页编辑弹窗会回传全量表单：与现值相同的进凭证字段必须被剔掉。"""
        tools, _ = mcp
        created = tools.create_expense({
            "category": "办公用品", "functional_category": "管理费用",
            "amount": "50.00", "expense_date": "2026-06-22",
            "payment_method": "company", "payment_status": "unpaid",
            "description": "虚构：全量回传",
        })
        expense_id = created["result"]["entity_id"]

        with pytest.raises(BusinessError) as blocked:
            tools.update_expense({
                "expense_id": expense_id,
                "description": "虚构：只改说明",
                "amount": "50.00",
                "category": "办公用品",
                "functional_category": "管理费用",
                "expense_date": "2026-06-22",
                "payment_method": "company",
            })
        assert blocked.value.code == ErrorCode.READONLY_DATA


class Test固定资产:
    def test_更新资产卡片(self, mcp):
        tools, db = mcp
        created = tools.create_fixed_asset({
            "name": f"虚构2h固定资产{uuid.uuid4().hex[:4]}",
            "cost": 6000.00,
            "depreciation_method": "年限平均法",
            "status": "在用",
            "tax_rate": "0",
            "payment_method": "company",
            "accumulated_depreciation": "0",
            "purchase_date": "2026-06-01",
            "salvage_rate": "0.05",
            "useful_life": 36,
            "category": "电子设备",
        })
        # create_fixed_asset 返回 {"result": <资产卡片序列化>}，标识在 result.id
        asset_id = created["result"]["id"]

        updated = tools.update_fixed_asset({
            "asset_id": asset_id, "name": "虚构2h固定资产（改名）",
        })
        assert updated["ok"] is True, updated

        db.expire_all()
        row = db.query(models.FixedAsset).filter(models.FixedAsset.id == asset_id).first()
        assert row is not None
        assert "改名" in row.name

    def test_单台折旧落凭证(self, mcp):
        tools, db = mcp
        created = tools.create_fixed_asset({
            "name": f"虚构2h折旧资产{uuid.uuid4().hex[:4]}",
            "cost": 3600.00,
            "depreciation_method": "年限平均法",
            "status": "在用",
            "tax_rate": "0",
            "payment_method": "company",
            "accumulated_depreciation": "0",
            "purchase_date": "2026-06-01",
            "salvage_rate": "0",
            "useful_life": 36,
            "category": "电子设备",
        })
        # create_fixed_asset 返回 {"result": <资产卡片序列化>}，标识在 result.id
        asset_id = created["result"]["id"]

        # 折旧从次月起：2026-06 建卡，6 月不提，7 月才提（会计准则的次月起提规则）
        result = tools.depreciate_fixed_asset({"asset_id": asset_id, "period": "2026-07"})
        assert result["ok"] is True, result

        db.expire_all()
        row = db.query(models.FixedAsset).filter(models.FixedAsset.id == asset_id).first()
        # 3600 / 36 个月 = 100/月
        assert Decimal(str(row.accumulated_depreciation_l4)) == Decimal("100.00")

    def test_处置必须显式给价格(self, mcp):
        """省略 disposal_price 不等于 0：缺值会被明确拒绝，不按全损记账。"""
        tools, _ = mcp
        created = tools.create_fixed_asset({
            "name": f"虚构2h处置资产{uuid.uuid4().hex[:4]}",
            "cost": 1200.00,
            "depreciation_method": "年限平均法",
            "status": "在用",
            "tax_rate": "0",
            "payment_method": "company",
            "accumulated_depreciation": "0",
            "purchase_date": "2026-06-01",
            "salvage_rate": "0",
            "useful_life": 12,
            "category": "电子设备",
        })
        # create_fixed_asset 返回 {"result": <资产卡片序列化>}，标识在 result.id
        asset_id = created["result"]["id"]

        with pytest.raises(BusinessError) as missing_price:
            tools.dispose_fixed_asset({"asset_id": asset_id, "disposal_date": "2026-07-01"})
        assert missing_price.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING

        disposed = tools.dispose_fixed_asset({
            "asset_id": asset_id, "disposal_price": 0, "disposal_date": "2026-07-01",
        })
        assert disposed["ok"] is True, disposed
