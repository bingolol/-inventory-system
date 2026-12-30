"""MCP 工具错误码护栏（#28 审核修复）。

确保 tools.py 不再构造无错误码的 BusinessError，新增领域错误码都有注册表模板，
并且模板占位符能由 data 填充。
"""
import ast
from pathlib import Path

import pytest

from errors import BusinessError, ErrorCode, ERROR_REGISTRY

TOOLS_PATH = Path(__file__).resolve().parents[2] / "mcp_server" / "tools.py"


def _business_error_calls():
    tree = ast.parse(TOOLS_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "BusinessError"):
            yield node


def test_mcp_tools_never_construct_error_without_code():
    offenders = []
    for node in _business_error_calls():
        code_values = [kw.value for kw in node.keywords if kw.arg == "code"]
        if not code_values or any(
            isinstance(value, ast.Constant) and value.value is None
            for value in code_values
        ):
            offenders.append(node.lineno)
    assert offenders == [], f"BusinessError 缺少明确错误码: {offenders}"


def test_mcp_has_no_manual_period_label_or_closed_message():
    source = TOOLS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    period_formats = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "strftime"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "%Y-%m"
    ]
    assert period_formats == [], f"不得手写属期 strftime: {period_formats}"
    def _period_expression(node):
        if isinstance(node, ast.Name):
            return "period" in node.id.lower() or "date" in node.id.lower()
        if isinstance(node, ast.Attribute):
            return "period" in node.attr.lower() or "date" in node.attr.lower()
        if isinstance(node, ast.Subscript):
            return _period_expression(node.value)
        return False

    period_slices = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant) and node.slice.value == 7
        and _period_expression(node.value)
    ]
    assert period_slices == [], f"不得手写属期 [:7] 切片: {period_slices}"
    helper = next(node for node in tree.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_period_closed")
    assert not any(isinstance(node, ast.Constant) and node.value == "user_message"
                   for node in ast.walk(helper)), "PERIOD_CLOSED helper 不得手写 user_message"
    offenders = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "BusinessError"):
            continue
        code = next((kw.value for kw in node.keywords if kw.arg == "code"), None)
        if not (isinstance(code, ast.Attribute) and code.attr == "PERIOD_CLOSED"):
            continue
        data = next((kw.value for kw in node.keywords if kw.arg == "data"), None)
        if isinstance(data, ast.Dict) and any(
                isinstance(key, ast.Constant) and key.value == "user_message"
                for key in data.keys):
            offenders.append(node.lineno)
    assert offenders == [], f"PERIOD_CLOSED 不得手写 user_message: {offenders}"


def test_every_error_code_has_registry_entry():
    missing = [code.value for code in ErrorCode if code not in ERROR_REGISTRY]
    assert missing == []


@pytest.mark.parametrize("code,data,expected", [
    (ErrorCode.PERIOD_CLOSED,
     {"period": "2026-07", "action": "直接补录"}, "2026-07 已月结，禁止直接补录"),
    (ErrorCode.DUPLICATE_DECLARATION,
     {"period": "2026-Q3", "tax_type_label": "增值税"}, "2026-Q3 已存在增值税申报记录"),
    (ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED,
     {"period": "2026-Q3", "tax_type_label": "企业所得税"}, "force=True"),
    (ErrorCode.MONTH_END_CONFIRM_REQUIRED,
     {"period": "2026-07"}, "require_confirm=False"),
    (ErrorCode.REVERSAL_ALREADY_DONE,
     {"entity_label": "发票", "entity_id": 7}, "发票 id=7 已红冲"),
    (ErrorCode.UNDO_NOT_AVAILABLE, {}, "没有可撤销的最近操作"),
    (ErrorCode.INVOICE_CERTIFICATION_INVALID,
     {"details": "只能认证专票"}, "只能认证专票"),
    (ErrorCode.RECEIPT_NOT_FOUND, {"receipt_id": 9}, "收款不存在: ID=9"),
    (ErrorCode.PAYMENT_NOT_FOUND, {"payment_id": 8}, "付款不存在: ID=8"),
])
def test_new_domain_error_templates_format(code, data, expected):
    message = BusinessError(code=code, data=data).message
    assert expected in message
    assert "{" not in message and "}" not in message


def test_invalid_date_string_is_structured_validation_error():
    from mcp_server.tools import _parse_date

    with pytest.raises(BusinessError) as exc:
        _parse_date("2026-13-40")
    assert exc.value.code is ErrorCode.VALIDATION_ERROR
    assert "无法解析日期" in exc.value.message


@pytest.mark.parametrize("call,expected_field", [
    ("create_payment", "payment_type"),
    ("create_receipt", "amount"),
    ("switch_taxpayer_type", "taxpayer_type"),
    ("certify_invoice", "invoice_id"),
])
def test_missing_required_fields_use_validation_error(call, expected_field):
    from mcp_server import tools

    with pytest.raises(BusinessError) as exc:
        getattr(tools, call)({})
    if call in ("create_payment", "create_receipt"):
        assert exc.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert exc.value.data["field"] == expected_field
    elif call == "switch_taxpayer_type":
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        # 用户可见消息只留中文，英文字段名放 data。
        assert "纳税人类型必填" in exc.value.message
        assert exc.value.data["field"] == expected_field
    else:
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert expected_field in exc.value.message


@pytest.mark.parametrize("arguments,expected_detail", [
    ({"taxpayer_type": "general"}, "生效日期必填"),
    ({"taxpayer_type": "general", "effective_date": ""}, "生效日期必填"),
    ({"taxpayer_type": "general", "effective_date": "2026-06"}, "不接受仅月份"),
    ({"taxpayer_type": "general", "effective_period": "2026-06"}, "已废弃按月份指定生效期间"),
])
def test_switch_taxpayer_type_requires_day_level_effective_date(arguments, expected_detail):
    """助手切换身份只接受日级生效日：缺日期、空串、只给月份、走废弃期间字段都在写库前拒绝。

    单元层不选账本：校验必须先于 require_account_id，否则下列子集会换成
    ACCOUNT_SELECTION_REQUIRED 抛出（那就是"校验被账本上下文挡住"的回归）。
    """
    from mcp_server import tools

    with pytest.raises(BusinessError) as failure:
        tools.switch_taxpayer_type(arguments)
    assert failure.value.code is ErrorCode.VALIDATION_ERROR
    assert expected_detail in failure.value.message
    assert failure.value.data.get("deprecated_field", failure.value.data.get("field")) == \
        ("effective_period" if "effective_period" in arguments else "effective_date")


def test_switch_taxpayer_type_dry_run_echoes_effective_date(monkeypatch):
    """未选账本仅参数预演，明确未核历史，不带写库结果键。"""
    from mcp_server import tools, account_context
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    result = tools.switch_taxpayer_type({
        "taxpayer_type": "general", "effective_date": "2026-06-17", "basis": "合成身份通知", "dry_run": True,
    })
    assert result["dry_run"] is True
    assert result["operation"] == "switch_taxpayer_type"
    assert result["effective_date"] == "2026-06-17"
    assert result["taxpayer_type"] == "general"
    assert result["basis"] == "合成身份通知"
    assert result["history_checked"] is False
    assert "effective_period" not in result
    # 写库分支才会返回的键，预演必须没有（少了这行，预演退化成真写入不会被发现）
    assert "result" not in result
    assert "2026-06-17" in result["accounting_hint"]


def test_switch_taxpayer_type_schema_requires_effective_date():
    """工具模板必须把 effective_date 声明成必填，且不再暴露按月份的生效期间。"""
    from mcp_server import tools

    template = next(item for item in tools.TOOL_TEMPLATES
                    if item["name"] == "switch_taxpayer_type")
    schema = template["inputSchema"]
    assert sorted(schema["required"]) == ["basis", "effective_date", "taxpayer_type"]
    assert set(schema["properties"]) == {"taxpayer_type", "effective_date", "basis", "dry_run"}
    assert "不得由助手虚构" in schema["properties"]["basis"]["description"]
    assert "必须具体到日" in schema["properties"]["effective_date"]["description"]
    assert "不接受仅月份" in template["description"]


def test_intake_face_incomplete_message_carries_missing_fields():
    """票面不完整时把缺失字段回给助手，不必回头读 REQUIRED_POSTING_FIELDS。"""
    missing = ['invoice_no', 'issue_date', 'tax_amount']
    error = BusinessError(
        code=ErrorCode.INTAKE_FACE_INCOMPLETE,
        data={'fields': '、'.join(missing), 'missing_fields': missing},
    )
    for field in missing:
        assert field in error.message
    assert error.data['missing_fields'] == missing


@pytest.mark.parametrize("relative_path", [
    "backend/services/intake_business.py",
    "backend/commands/intake_commands.py",
])
def test_intake_face_incomplete_raises_with_fields(relative_path):
    """两个抛出点都要把 fields 放进 data；只放 action_data 不会渲染进文案。"""
    path = Path(__file__).resolve().parents[2] / relative_path
    tree = ast.parse(path.read_text(encoding='utf-8'))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == 'BusinessError'
        and any(isinstance(kw.value, ast.Attribute)
                and kw.value.attr == 'INTAKE_FACE_INCOMPLETE'
                for kw in node.keywords if kw.arg == 'code')
    ]
    assert calls, f'{relative_path} 未找到 INTAKE_FACE_INCOMPLETE 抛出点'
    for node in calls:
        data = next((kw.value for kw in node.keywords if kw.arg == 'data'), None)
        assert isinstance(data, ast.Dict), f'{relative_path}:{node.lineno} 缺少 data'
        keys = {key.value for key in data.keys if isinstance(key, ast.Constant)}
        assert {'fields', 'missing_fields'} <= keys, (
            f'{relative_path}:{node.lineno} 的 data 缺字段: {keys}')


def test_intake_product_invalid_message_carries_judgement():
    """产品判据错误要说清用途与库存管理的对应关系，不让助手猜。"""
    reason = '产品“A4纸”的库存管理设置与用途“resale”不符，应选管理库存（track_inventory=true）的产品'
    error = BusinessError(
        code=ErrorCode.INTAKE_PRODUCT_INVALID,
        data={'reason': reason, 'product_id': 7, 'purpose': 'resale',
              'expected_track_inventory': True},
    )
    assert reason in error.message
    assert error.data['expected_track_inventory'] is True


def test_business_validation_error_exposes_field_paths_and_legal_values():
    """非法用途的合法值在 Pydantic msg 里，必须随 data.fields 出给助手。"""
    from mcp_server.tools import _business_command
    from schemas.intake_business import SaveFactsInput

    with pytest.raises(BusinessError) as exc:
        _business_command(
            {'intake_id': 1, 'expected_revision': 0,
             'changes': {'purpose': '办公用品销售'}},
            object(), SaveFactsInput,
        )
    assert exc.value.code is ErrorCode.INTAKE_PARAMETERS_INVALID
    purpose_error = next(
        field for field in exc.value.data['fields']
        if field['field'] == 'changes.purpose')
    assert purpose_error['type'] == 'value_error'
    assert '合法值' in purpose_error['msg']
    assert 'resale' in purpose_error['msg']


def test_intake_tool_descriptions_expose_judgements():
    """录账工具说明要自带判据：枚举、一次性令牌、日期格式。"""
    import json

    from mcp_server import tools

    descriptions = {item['name']: item['description']
                    for item in tools.TOOL_TEMPLATES}
    facts = descriptions['save_intake_business_facts']
    assert 'resale' in facts and 'service' in facts
    assert 'expected_revision' in facts
    assert 'preview_token' in descriptions['preview_intake_business']
    execute = descriptions['execute_intake_business']
    assert 'preview_token' in execute and 'INTAKE_PREVIEW_STALE' in execute
    update = next(item for item in tools.TOOL_TEMPLATES
                  if item['name'] == 'update_invoice_intake')
    dumped = json.dumps(update, ensure_ascii=False)
    # 日期口径是 YYYY-MM-DD；带时区的时刻按北京时间取日期，不要求 RFC3339
    assert '2026-12-08' in dumped
    assert 'YYYY-MM-DD' in dumped
    assert 'RFC3339' not in dumped
