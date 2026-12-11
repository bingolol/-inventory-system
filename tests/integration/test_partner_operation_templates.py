"""供应商和客户模板使用正式接口并保留用户填写的资料。"""

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest


# 模板已归档：AI 侧 HTTP 通道停用后，这些脚本只作历史参考，路径随之移到 docs/历史/
TEMPLATE_DIR = (Path(__file__).resolve().parents[2] / "docs" / "历史"
                / "归档_AI_HTTP通道模板" / "templates")


@pytest.mark.parametrize(
    ("filename", "function_name", "endpoint"),
    [
        ("03_suppliers.py", "create_supplier", "/api/suppliers"),
        ("04_customers.py", "create_customer", "/api/customers"),
    ],
)
def test_partner_template_preserves_fields_and_duplicate_confirmation(
    client, monkeypatch, filename, function_name, endpoint
):
    spec = importlib.util.spec_from_file_location("partner_template", TEMPLATE_DIR / filename)
    template = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(template)
    headers = {"X-Account-ID": "1", "X-Operator": "user"}
    monkeypatch.setattr(template, "post", lambda path, body: client.post(path, json=body, headers=headers).json())
    create = getattr(template, function_name)
    name = f"模板往来单位-{uuid4().hex[:8]}"

    with pytest.raises(TypeError):
        create(name=name)

    first = create(name=name, contact_person="联系人", taxpayer_id="TEST-TAX-ID", confirm_duplicate_name=False)
    first_id = first["entity_id"]
    stored = client.get(f"{endpoint}/{first_id}", headers=headers)
    assert stored.status_code == 200, stored.text
    assert stored.json()["contact"] == "联系人"
    assert stored.json()["tax_id"] == "TEST-TAX-ID"

    duplicate = create(name=name, confirm_duplicate_name=False)
    assert duplicate["error"]["code"] == "PARTNER_NAME_SUSPECTED_DUPLICATE"
    confirmed = create(name=name, confirm_duplicate_name=True)
    assert confirmed["entity_id"] != first_id
