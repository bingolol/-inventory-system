"""所有写工具走同一个预演口径：schema 暴露 dry_run，描述写明同一句话。"""
from helpers import get_account_id, uniq
from mcp_server import account_context, tool_spec, tools
from models import SaleOrder

# 本批迁入 WriteTool 的写工具：预演必须回显参数并说明本次会计影响。
BATCH_TOOLS = tuple("""
extract_invoice_intake update_invoice_intake upload_invoice_intake
save_intake_business_facts execute_intake_business save_report_version
attach_report_evidence review_report_evidence declare_report_submission
export_report_version save_todo_decision decide_report_warning
save_report_baseline save_explanation_draft confirm_explanation_draft
setup_basic_data add_bank_account add_product add_customer add_supplier
create_no_invoice_purchase create_no_invoice_sale
cancel_purchase_order cancel_sale_order return_purchase_order return_sale_order
adjust_inventory approve_inventory_adjustment create_opening_balance
record_historical_tax_evidence create_recurring_expense_plan
decide_recurring_expense_period add_qualification_fact update_qualification_fact
delete_qualification_fact apply_receivable_reconciliation
revert_receivable_reconciliation update_product delete_product update_expense
delete_expense update_fixed_asset depreciate_fixed_asset dispose_fixed_asset
update_supplier update_customer delete_supplier delete_customer
""".split())


def _write_specs():
    return {value.operation: value for value in vars(tools).values()
            if isinstance(value, tool_spec.WriteTool)}


def test_every_write_tool_exposes_dry_run():
    templates = {template["name"]: template for template in tools.TOOL_TEMPLATES}
    sentence = tools._DRY_RUN_TOOL_SENTENCE

    for operation, spec in sorted(_write_specs().items()):
        template = templates[operation]
        schema = template["inputSchema"]
        dry_run = schema["properties"]["dry_run"]

        assert dry_run["type"] == "boolean", operation
        assert dry_run["default"] is False, operation
        assert "dry_run" not in schema.get("required", []), operation
        expected = sentence
        if operation == "create_no_invoice_sale_with_receipt":
            expected = tools._ATOMIC_DRY_RUN_SENTENCE
            assert "先申请应用确认" in expected and sentence not in template["description"]
        elif operation in ("adjust_inventory", "approve_inventory_adjustment"):
            # 库存盘点类：预演不改库存、正式执行要先申请确认，口径比通用句更严。
            expected = tools._INVENTORY_DRY_RUN
        elif operation == "create_cash_flow":
            expected = tools.CREATE_CASH_FLOW_HINT
        assert dry_run["description"] == expected, operation
        assert expected in template["description"], operation


def _prepared_no_invoice_sale(spec, monkeypatch):
    """过账型预演需要真实的已选测试账本和经 prepare 校验的请求。"""
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    product = tools.add_product({
        "name": "模拟预演维修服务", "sku": uniq("SALE-PREVIEW-HINT"),
        "category": "服务", "unit": "次", "track_inventory": False,
    })["product"]
    arguments = {
        "business_date": "2026-06-02", "payment_status": "unpaid",
        "items": [{"product_id": product["id"], "quantity": 1, "gross_unit_price": "240.00"}],
        "idempotency_key": uniq("mcp-sale-preview-hint"),
    }
    return arguments, spec.prepare(arguments)


def _opening_actual_preview_case(db, monkeypatch, spec):
    from tests.integration.test_ledger_identity import _mcp_auth, _physical_snapshot
    from tests.integration.test_opening_correction_478 import _opening_payload

    context = _mcp_auth(db, monkeypatch)
    own, = [row for row in context["accounts"] if row["id"] == get_account_id()]
    selected = tools.set_current_account({
        "account_id": own["id"], "instance_id": context["identity"]["instance_id"],
        "ledger_uid": own["ledger_uid"],
    })
    assert selected["current_account"]["ledger_uid"] == own["ledger_uid"]
    args = {**_opening_payload("2026-01-01", paid="100"), "accounts_receivable": "100", "force": False}
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    preview = spec.preview(spec.prepare(args))
    assert preview.extra["request"] == args
    assert preview.extra["preview_scope"] == "opening_correction"
    assert preview.extra["preview"]["can_apply"] is True
    assert preview.extra["preview"]["review"] is None
    assert preview.accounting_hint == spec.hint
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before
    return preview


def test_opening_actual_preview_contract(client, fresh_tables, db, monkeypatch):
    preview = _opening_actual_preview_case(db, monkeypatch, _write_specs()["create_opening_balance"])
    actual = preview.extra["preview"]
    assert actual["action"] == "create"
    assert actual["has_existing"] is False and actual["requires_confirm"] is False
    assert actual["existing_openings"] == []
    assert actual["date"] == actual["after"]["date"] == "2026-01-01"


def test_every_batch_tool_preview_states_accounting_impact(client, fresh_tables, db, monkeypatch):
    """预演除了回显参数，还要有一句本次的会计影响。

    默认要求预演与正式回执同一句（防止两处说法漂移）。例外是库存盘点类：
    正式回执说「库存已调整」，预演必须说「仅预演，库存未调整」——同一句会让
    用户以为预演已经改了库存。这类工具的预演口径单独声明，这里只要求它
    非空且确实点明「预演/未调整」。
    """
    specs = _write_specs()
    PREVIEW_SPECIFIC_HINT = {"adjust_inventory", "approve_inventory_adjustment"}

    for operation in BATCH_TOOLS:
        spec = specs[operation]
        assert spec.hint.strip(), operation

        if operation == "add_bank_account":
            # 开户预演现在与正式共用必填项与账本；不能再给空入参宣称预演成功。
            from models import BankAccount
            monkeypatch.setattr(account_context, "_current_account_id", 0)
            identity = tools.get_connection_context({})["identity"]
            tools.set_current_account({"account_id": get_account_id(),
                                       "instance_id": identity["instance_id"]})
            args = {"bank_name": "模拟开户预演", "account_number": "SYN-ONLY-PREVIEW"}
            count = db.query(BankAccount).count()
            preview = spec.preview(spec.prepare(args))
            assert preview.extra["request"] == args
            assert db.query(BankAccount).count() == count
        elif operation == "create_no_invoice_sale":
            arguments, prepared = _prepared_no_invoice_sale(spec, monkeypatch)
            orders_before = db.query(SaleOrder).count()
            preview = spec.preview(prepared)
            assert preview.extra["request"] == arguments
            assert db.query(SaleOrder).count() == orders_before
            receipt = tools.create_no_invoice_sale(arguments)
            assert receipt["ok"] is True
            assert receipt["accounting_hint"] == preview.accounting_hint
        elif operation == "create_opening_balance":
            preview = _opening_actual_preview_case(db, monkeypatch, spec)
        elif operation in ("save_report_version", "confirm_explanation_draft"):
            # 这两项必须凭已选账本及真实指纹/草稿核对，不能用空参数预演。
            # 具体 request 与会计提示在 test_mcp_first_report_preview 通过真实 MCP 核验。
            continue
        else:
            preview = spec.preview({"arguments": {}})
        if operation in PREVIEW_SPECIFIC_HINT:
            assert preview.accounting_hint.strip(), operation
            assert "仅预演" in preview.accounting_hint, operation
        else:
            assert preview.accounting_hint == spec.hint, operation
        assert "request" in preview.extra, operation


def test_handlers_and_specs_use_the_same_operations():
    """写工具必须经 tool_spec.run 出入，不再留未登记的公开写入口。"""
    handlers = set(tools.TOOL_HANDLERS)

    for operation in sorted(_write_specs()):
        assert operation in handlers, operation
        assert callable(getattr(tools, operation)), operation
