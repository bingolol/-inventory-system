"""#141 422 合法值提示按接口路径拆分：同名字段 type 各接口列各自的合法值，互不串扰。"""
import pytest

from main import FIELD_ENUM_MAP, FIELD_ENUM_MAP_BY_PATH
from tests.helpers import headers


def _details_of(response):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    return error


def _fixed_asset_payload(**overrides):
    payload = {

        "accumulated_depreciation": 0, "tax_rate": 0, "payment_method": 'company',
        "asset_code": "FA-PATHSCOPE-001",
        "name": "虚构路径口径设备",
        "category": "机器设备",
        "original_value": "1000.00",
        "salvage_rate": "0",
        "useful_life": 12,
        "depreciation_method": "年限平均法",
        "start_date": "2026-01-01",
        "status": "在用",
    }
    payload.update(overrides)
    return payload


def test_cash_flow_create_type_lists_directions_not_personal_types(client):
    response = client.post("/api/cash-flows/transactions", json={
        "type": "支出", "amount": "100.00", "transaction_date": "2026-01-05",
        # 对方科目必填（#251）；本用例只验 type 字段的合法值提示
        "counter_account_code": "6001",
    }, headers=headers())
    error = _details_of(response)
    details = error["data"]["details"]

    assert error["data"]["field"] == "type"
    assert "收支方向" in details
    assert "支出" in details
    assert "inflow、outflow" in details
    assert "income" not in details and "expense" not in details


def test_cash_flow_update_type_lists_directions_not_personal_types(client):
    response = client.put("/api/cash-flows/transactions/1", json={"type": "支出"}, headers=headers())
    details = _details_of(response)["data"]["details"]

    assert "收支方向" in details
    assert "inflow、outflow" in details
    assert "income" not in details and "expense" not in details


def test_personal_transaction_type_lists_personal_types_not_directions(client):
    response = client.post("/api/personal", json={
        "type": "inflow", "amount": "100.00", "date": "2026-01-05",
    }, headers=headers())
    details = _details_of(response)["data"]["details"]

    assert "个人流水类型" in details
    assert "income、expense" in details
    assert "outflow" not in details


def test_fixed_asset_status_still_lists_asset_status_after_path_refactor(client):
    response = client.post("/api/fixed-assets", json=_fixed_asset_payload(status="in_use"), headers=headers())
    details = _details_of(response)["data"]["details"]

    assert "资产状态" in details
    assert "在用、停用、报废、已冲红" in details


def test_unmapped_field_at_mapped_path_falls_back_to_global_enum_list(client):
    """payment_method 不在路径表里，命中 /api/fixed-assets 前缀后仍要回退全局表拿到清单。"""
    response = client.post("/api/fixed-assets", json=_fixed_asset_payload(payment_method="转账"), headers=headers())
    details = _details_of(response)["data"]["details"]

    assert "收付款方式" in details
    assert "company、private_advance" in details


@pytest.mark.parametrize("field", ["type", "category"])
def test_ambiguous_field_names_leave_the_global_enum_table(field):
    assert field not in FIELD_ENUM_MAP


def test_type_maps_only_its_two_ambiguous_paths():
    assert FIELD_ENUM_MAP_BY_PATH["/api/personal"]["type"] == "personal_transaction_type"
    assert FIELD_ENUM_MAP_BY_PATH["/api/cash-flows"]["type"] == "transaction_type"


def test_category_is_mapped_only_on_the_asset_paths():
    """类别只在资产接口入表：费用与个人流水的 category 仍走各自的 *_CATEGORY_INVALID 模板。"""
    assert "category" not in FIELD_ENUM_MAP
    assert FIELD_ENUM_MAP_BY_PATH["/api/fixed-assets"]["category"] == "asset_categories"
    assert FIELD_ENUM_MAP_BY_PATH["/api/invoices"]["category"] == "asset_categories"
    assert all("category" not in mapping for prefix, mapping in FIELD_ENUM_MAP_BY_PATH.items()
               if prefix not in ("/api/fixed-assets", "/api/invoices"))
