"""tool_spec 适配器自身的直接测试。

之前这个适配器没有直接用例：写工具的回执形状、预演文案、序列化都靠各工具
间接覆盖，改一处适配器只能等某个工具的行为测试先红。这里把适配器的契约
单独钉住，20 个写工具共用同一份判据。
"""
from datetime import date
from decimal import Decimal

import pytest

from mcp_server import tool_spec
from errors import BusinessError, ErrorCode


def _spec(**overrides):
    base = dict(
        operation="demo",
        prepare=lambda arguments: {"arguments": arguments, "value": Decimal("12.30")},
        preview=lambda payload: tool_spec.Preview(
            amount_with_tax=payload["value"], tax_amount=Decimal("1.30"),
            extra={"note": "预演"}, accounting_hint="预演提示",
        ),
        execute=lambda payload: {"id": 7, "day": date(2026, 3, 1)},
    )
    base.update(overrides)
    return tool_spec.WriteTool(**base)


def test_dry_run_envelope_keeps_fixed_keys_and_message():
    out = tool_spec.run(_spec(), {"dry_run": True})

    assert list(out) == ["ok", "dry_run", "operation", "message", "accounting_hint",
                         "amount_with_tax", "tax_amount", "note"]
    assert out["ok"] is True and out["dry_run"] is True
    assert out["operation"] == "demo"
    assert out["message"] == tool_spec.DRY_RUN_MESSAGE
    assert out["amount_with_tax"] == 12.3
    assert out["tax_amount"] == 1.3


def test_default_shape_order_and_serialization():
    out = tool_spec.run(_spec(
        extra=lambda result, payload: {"extra_key": 1},
        amount=lambda payload: payload["value"],
        after_result=lambda result, payload: {"after_key": 2},
        warnings=lambda result, payload: ["w"],
        hint="正式提示",
    ), {})

    assert list(out) == ["ok", "operation", "extra_key", "result", "amount",
                         "after_key", "warnings", "accounting_hint"]
    assert out["result"] == {"id": 7, "day": "2026-03-01"}
    assert out["amount"] == 12.3


def test_empty_hint_is_omitted_and_warnings_list_is_kept():
    out = tool_spec.run(_spec(warnings=lambda result, payload: []), {})

    assert "accounting_hint" not in out
    # 空列表是「查过了, 没有警告」；只有 None 才表示「不出该键」
    assert out["warnings"] == []


def test_shape_override_replaces_default_envelope():
    out = tool_spec.run(_spec(shape=lambda result, payload: {"ok": True, "custom": result["id"]}), {})

    assert out == {"ok": True, "custom": 7}


def test_serialize_handles_nested_values_and_private_fields():
    class Row:
        def __init__(self):
            self.id = 3
            self.price = Decimal("5.50")
            self._hidden = "x"

    assert tool_spec.serialize({
        "rows": [Row()],
        "when": date(2026, 1, 2),
    }) == {"rows": [{"id": 3, "price": 5.5}], "when": "2026-01-02"}


def test_prepare_error_propagates_and_execute_is_not_called():
    called = []

    def _boom(arguments):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "缺参数"})

    spec = _spec(prepare=_boom, execute=lambda payload: called.append(1))
    with pytest.raises(BusinessError):
        tool_spec.run(spec, {})
    assert called == []


def test_custom_shape_gets_hint_from_spec_only():
    out = tool_spec.run(_spec(
        shape=lambda result, payload: {"ok": True, "custom": result["id"]},
        hint="正式提示",
    ), {})

    # shape 只写自己特有的字段; accounting_hint 由 spec.hint 统一追加在末尾
    assert list(out) == ["ok", "custom", "accounting_hint"]
    assert out["accounting_hint"] == "正式提示"
