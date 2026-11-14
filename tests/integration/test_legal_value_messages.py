"""#144 合法值提示的渲染口径：全中文、顿号清单、不吐 Python 集合字面量与英文内部字段名。"""
import re

import pytest
from helpers import make_headers

from errors import BusinessError, ErrorCode, legal_values_text
from enums import (DEPRECIATION_METHODS, EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES,
                   INVOICE_DIRECTION_VALUES, PERSONAL_ADVANCE_DEBIT_ACCOUNTS,
                   PERSONAL_EXPENSE_CATEGORIES)

HEADERS = make_headers()
# 消息里出现这些形态就是把内部实现吐给了用户（Error-AP4）
_INTERNAL_MARKERS = ("[", "]", "'", "\"", "{", "}")


def _assert_readable(message: str, values) -> None:
    assert legal_values_text(values) in message, message
    assert "合法值：" in message, message
    leaked = [marker for marker in _INTERNAL_MARKERS if marker in message]
    assert not leaked, f"消息里出现内部实现形态 {leaked}：{message}"


def _error_payload(resp) -> dict:
    payload = resp.json()
    assert resp.status_code == 422, resp.text
    if "error" in payload:
        return payload["error"]
    # 走 operation_result 信封的入口（费用/个人流水）把 BusinessError 塞在 entity 里
    entity = payload.get("entity") or {}
    assert "error" in entity, f"错误响应结构变化：{payload}"
    return entity["error"]


def test_expense_category_message_is_plain_text(client):
    resp = client.post("/api/expenses", json={
        "functional_category": '管理费用', "payment_status": 'unpaid',
        "category": "类别随手写", "amount": 100,
        "expense_date": "2026-06-24", "payment_method": "company",
    }, headers=HEADERS)
    error = _error_payload(resp)
    assert error["code"] == ErrorCode.EXPENSE_CATEGORY_INVALID.value
    _assert_readable(error["message"], EXPENSE_CATEGORIES)
    assert "类别随手写" in error["message"]
    assert error["action"] == "user_select"
    assert set(error["action_data"]["options"]) == set(EXPENSE_CATEGORIES)


def test_expense_update_category_message_is_readable_and_points_to_reversal(client):
    """更新接口不收类别：消息要说清「进凭证的字段不能原地改」并指向冲红。

    判据变化的原因：类别属于进凭证的字段，更新接口在参数契约层就拒（先于合法值
    判定），所以这里不再可能走到 EXPENSE_CATEGORY_INVALID。仍然钉两件事：
    消息全中文可读（不吐内部实现形态）、正确做法指向冲红重录。
    """
    resp = client.put("/api/expenses/1", json={"category": "类别随手写"}, headers=HEADERS)
    error = _error_payload(resp)
    assert error["code"] == ErrorCode.VALIDATION_ERROR.value
    assert "费用类别" in error["message"], error["message"]
    assert "冲红" in error["ai_instruction"], error["ai_instruction"]
    leaked = [marker for marker in _INTERNAL_MARKERS if marker in error["message"]]
    assert not leaked, f"消息里出现内部实现形态 {leaked}：{error['message']}"


def test_personal_category_message_names_the_direction_in_chinese(client):
    resp = client.post("/api/personal", json={
        "type": "expense", "category": "类别随手写", "amount": 88, "date": "2026-06-24",
    }, headers=HEADERS)
    error = _error_payload(resp)
    assert error["code"] == ErrorCode.PERSONAL_CATEGORY_INVALID.value
    _assert_readable(error["message"], PERSONAL_EXPENSE_CATEGORIES)
    # 收支方向与字段名都要说人话：出现 income/expense/category 判失败
    assert "支出" in error["message"], error["message"]
    assert not re.search(r"\b(category|type|income|expense)\b", error["message"]), error["message"]


def test_personal_advance_debit_account_message_lists_codes():
    from schemas.personal_advance import PersonalAdvanceCreate

    with pytest.raises(BusinessError) as caught:
        PersonalAdvanceCreate(
            advancer_name="张三", amount=100, advance_date="2026-06-24",
            debit_account_code="9999",
        )
    error = caught.value
    assert error.code == ErrorCode.PERSONAL_ADVANCE_DEBIT_ACCOUNT_INVALID
    assert error.action.value == "user_select"
    _assert_readable(error.message, PERSONAL_ADVANCE_DEBIT_ACCOUNTS)
    assert not re.search(r"\bdebit_account_code\b", error.message), error.message


def test_invoice_link_order_type_message_uses_chinese_document_names():
    from crud.invoice_linkage import validate_link_target

    with pytest.raises(BusinessError) as caught:
        validate_link_target(None, 1, "banana", 1)
    message = caught.value.message
    assert caught.value.code == ErrorCode.INVOICE_LINK_ORDER_TYPE_INVALID
    assert "销售订单、采购订单、费用记录、固定资产" in message, message
    assert not re.search(r"\b(sale_order|purchase_order|fixed_asset|order_type)\b", message), message


def test_schema_validator_messages_are_readable():
    """py310 兼容改写引入的 ValueError 也会被包进 422 消息：同样不得吐集合字面量（#144 第 9、10 处）。"""
    from pydantic import ValidationError

    from schemas.intake_business import BusinessFacts
    from schemas.tax_check import TaxCheckInvoiceLine

    with pytest.raises(ValidationError) as intake:
        BusinessFacts.model_validate({"functional_category": "营业成本"})
    message = intake.value.errors()[0]["msg"]
    _assert_readable(message, EXPENSE_FUNCTIONAL_CATEGORIES)
    assert not re.search(r"\bfunctional_category\b", message), message

    with pytest.raises(ValidationError) as check:
        TaxCheckInvoiceLine.model_validate({

            "certification_status": 'n_a', "is_red_invoice": False,
            "direction": "sideways", "invoice_no": "x", "issue_date": "2026-06-01",
            "invoice_type": "ordinary", "amount_without_tax_exact": "1", "tax_amount_exact": "0",
        })
    message = check.value.errors()[0]["msg"]
    _assert_readable(message, INVOICE_DIRECTION_VALUES)
    assert not re.search(r"\bdirection\b", message), message


def test_knowledge_rule_filter_messages_are_readable():
    """一条错误码服务四种过滤参数：details 允许带合法值，但必须已渲染成顿号清单。"""
    from knowledge.spec import DOMAINS
    from services.knowledge_rules import _validate_filters

    with pytest.raises(BusinessError) as caught:
        _validate_filters("banana", None, None, None, None, None)
    message = caught.value.message
    _assert_readable(message, DOMAINS)
    assert "规则领域" in message, message


def test_mcp_create_expense_raises_the_readable_message(client):
    """记账助手拿到的就是这条消息：走命令层，也必须已切到注册模板（#144）。"""
    from helpers import get_account_id
    from mcp_server import tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(), "instance_id": identity["instance_id"]})
    with pytest.raises(BusinessError) as caught:
        tools.create_expense({
"payment_status": 'unpaid',"category": "类别随手写", "amount": 100, "expense_date": "2026-06-24",
                              "functional_category": "管理费用", "payment_method": "company"})
    error = caught.value
    assert error.code == ErrorCode.EXPENSE_CATEGORY_INVALID
    _assert_readable(error.message, EXPENSE_CATEGORIES)


def test_depreciation_preview_accepts_the_truth_source_method(client):
    """全系统真相源是「年限平均法」，接口曾只认「直线法」，按枚举值调用会被自己判非法。"""
    resp = client.get(
        "/api/accounting/depreciation?method=年限平均法&original_value=12000"
        "&salvage_rate=0.05&useful_life=12&months_used=3", headers=HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["valid"] is True, resp.text


def test_receipt_method_message_matches_payment_domain(client):
    """收款方式与付款方式同域（PaymentMethod）：非法值 422 提示中文标签 + 顿号清单。"""
    resp = client.post("/api/receipts", json={
        "receipt_type": "sale", "related_entity_type": "sale_order",
        "related_entity_id": 1, "amount": 100,
        "receipt_method": "bank_transfer", "receipt_date": "2026-06-24",
    }, headers=HEADERS)
    error = _error_payload(resp)
    assert error["code"] == "VALIDATION_ERROR", error
    details = error["data"]["details"]
    assert "收款方式" in details, details
    assert "bank_transfer" in details, details
    assert "company、private_advance" in details, details
    assert not re.search(r"\breceipt_method\b", details), details


def test_receipt_schema_shares_payment_method_pattern():
    """schema 层同款拦截：收款只认 PaymentMethod 值域，与付款同一真相源。"""
    from pydantic import ValidationError

    from schemas.receipt import ReceiptCreate

    with pytest.raises(ValidationError) as caught:
        ReceiptCreate.model_validate({
            "receipt_type": "sale", "related_entity_type": "sale_order",
            "related_entity_id": 1, "amount": 100,
            "receipt_method": "现金", "receipt_date": "2026-06-24",
        })
    assert any(err["type"] == "string_pattern_mismatch" for err in caught.value.errors())

    accepted = ReceiptCreate.model_validate({
        "receipt_type": "sale", "related_entity_type": "sale_order",
        "related_entity_id": 1, "amount": 100,
        "receipt_method": "private_advance", "receipt_date": "2026-06-24",
    })
    assert accepted.receipt_method == "private_advance"


def test_depreciation_preview_message_derives_from_the_enum(client):
    resp = client.get(
        "/api/accounting/depreciation?method=直线法&original_value=12000"
        "&salvage_rate=0.05&useful_life=12&months_used=3", headers=HEADERS)
    violations = resp.json()["violations"]
    _assert_readable(violations[0], DEPRECIATION_METHODS)
    assert "直线法" not in violations[0].split("合法值：")[1], violations
