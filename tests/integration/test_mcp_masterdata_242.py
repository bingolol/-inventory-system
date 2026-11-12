"""#242：MCP 与收件不再猜主数据与布尔真相源。

口径（§2.9）：主数据（商品类别、计量单位）与布尔真相源（track_inventory、
has_invoice）缺值时不许替用户猜「商品」「个」「追踪库存」「有票」——
这些值会直接进主数据、决定进不进 COGS 取数路径、决定收件是否按有票入账。
缺值一律抛 TRUTH_SOURCE_FIELD_MISSING，由助手回头追问用户。
"""
import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id
from mcp_server import tools


def _set_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                              "instance_id": identity["instance_id"]})


class Test商品主数据不再猜:
    """add_product：category/unit/track_inventory 三项缺值即拒。"""

    @pytest.mark.parametrize(
        "payload,expected_fragment",
        [
            ({"name": "虚构商品甲", "unit": "个", "track_inventory": True}, "商品类别"),
            ({"name": "虚构商品乙", "category": "商品", "track_inventory": True}, "计量单位"),
            ({"name": "虚构商品丙", "category": "商品", "unit": "个"}, "追踪库存"),
        ],
        ids=["缺商品类别", "缺计量单位", "缺是否追踪库存"],
    )
    def test_缺必填项被拒(self, client, db, payload, expected_fragment):
        _set_account()
        payload = {**payload, "sku": f"SKU-242-{expected_fragment}"}
        with pytest.raises(BusinessError) as caught:
            tools.add_product(payload)
        assert caught.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert expected_fragment in caught.value.message, caught.value.message

    def test_显式不追踪库存被正常接受(self, client, db):
        """显式 False 必须通过：缺值与显式 False 可区分，这是本票要钉住的第二条。"""
        _set_account()
        result = tools.add_product({"name": "虚构服务丁", "sku": "SKU-242-SVC",
                                    "category": "服务",
                                    "unit": "次", "track_inventory": False})
        assert result["ok"] is True, result
        assert result["product"]["track_inventory_l3"] is False, result

    def test_显式追踪库存被正常接受(self, client, db):
        _set_account()
        result = tools.add_product({"name": "虚构实物戊", "sku": "SKU-242-GOODS",
                                    "category": "商品",
                                    "unit": "个", "track_inventory": True})
        assert result["ok"] is True, result
        assert result["product"]["track_inventory_l3"] is True, result

    def test_缺SKU被拒(self, client, db):
        """SKU 同账本必填：助手不得用名称猜一个可能撞车的编码。"""
        _set_account()
        with pytest.raises(BusinessError) as caught:
            tools.add_product({"name": "虚构商品己", "category": "商品",
                               "unit": "个", "track_inventory": True})
        assert caught.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert "商品编码" in caught.value.message, caught.value.message

    def test_重复SKU被拒(self, client, db):
        """同一账本内 SKU 重复返回可读错误，不透出 SQLite IntegrityError。"""
        _set_account()
        tools.add_product({"name": "虚构编码商品甲", "sku": "SKU-242-DUP",
                           "category": "商品", "unit": "个", "track_inventory": True})
        with pytest.raises(BusinessError) as caught:
            tools.add_product({"name": "虚构编码商品乙", "sku": "sku-242-dup",
                               "category": "商品", "unit": "个", "track_inventory": True})
        assert caught.value.code == ErrorCode.PRODUCT_SKU_DUPLICATE
        assert caught.value.data["sku"] == "SKU-242-DUP"