"""月结闸门调用点与角色冻结（#439，统一业务影响计划及实物观察）。

普通写请求仅由 dispatch 统一核验已声明日期和唯一期间判据。
真实影响观察在统一事务内独立复核实际日期。期间开关及其原次回读使用
相同判据验证自身状态，不属于另一个普通写入入口。提前只读/回滚试写
预演及状态展示亦使用唯一判据。新增/移动调用必须逐一核实角色，不能
凭文件名、函数名前缀或存在业务测试自动豁免。
"""
import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS_DIR = REPO_ROOT / "backend" / "commands"

GATE = "_assert_period_open"
CRITERION = "is_period_closed"
LABEL = "period_label"

GATE_CALLS_BY_ROLE = {
    "唯一正式派发写闸": (
        ("backend/commands/base.py", "dispatch"),
    ),
    "真实只读预演使用同一闸": (
        ("backend/commands/advance_allocation_commands.py", "preview_allocate_repayment"),
        ("backend/commands/orders/_return_request.py", "preview_purchase_return"),
    ),
    "保存点试写后回滚的预演使用同一闸": (
        ("backend/commands/orders/_no_invoice_receipt.py", "preview_no_invoice_sale_with_receipt"),
    ),
    "只读处置证据预备前提前过同一闸，先保原次且防闭期折旧误报": (
        ("backend/commands/impact_asset_disposal.py", "_resolve"),
    ),
}
CRITERION_CALLS_BY_ROLE = {
    "派发统一日闸": (
        ("backend/commands/base.py", "_assert_period_open"),
    ),
    "统一实物核验记录进场日期及提交前实际影响": (
        ("backend/commands/impact_runtime.py", "prepare_impact_frame"),
        ("backend/commands/impact_runtime.py", "_validate_actual_frames"),
    ),
    "开关期域实际状态与闭期原次核验": (
        ("backend/commands/impact_period_control.py", "_control_resolve"),
        ("backend/commands/impact_period_control.py", "_month_prior"),
        ("backend/commands/impact_period_control.py", "_month_read"),
        ("backend/commands/impact_period_control.py", "_month_read"),
        ("backend/commands/impact_period_control.py", "_month_resolve"),
        ("backend/commands/month_end.py", "_month_read_prior"),
    ),
    "只读状态及编辑提示": (
        ("backend/commands/month_end_read.py", "_closed_state"),
        ("backend/commands/orders/_sale.py", "sale_edit_options"),
    ),
}
LABEL_CALLS_BY_ROLE = {
    "派发唯一期间拒绝文案": (
        ("backend/commands/base.py", "_assert_period_open"),
    ),
    "只读编辑提示": (
        ("backend/commands/orders/_sale.py", "sale_edit_options"),
    ),
}


def _expected(roles):
    # Keep exact counts, including independent call sites within one function.
    return sorted(site for sites in roles.values() for site in sites)


def _call_sites(name):
    """按语法树找命令层里某函数的全部调用点，回 (文件, 所在函数/方法) 排序列表。"""
    sites = []
    for path in sorted(COMMANDS_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def visit(node, owners):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                owners = owners + [node.name]
            if isinstance(node, ast.Call):
                func = node.func
                callee = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if callee == name:
                    sites.append((relative, ".".join(owners) or "<module>"))
            for child in ast.iter_child_nodes(node):
                visit(child, owners)

        visit(tree, [])
    return sorted(sites)


def test_gate_call_sites_only_dispatch_and_readonly_preview():
    actual = _call_sites(GATE)
    expected = _expected(GATE_CALLS_BY_ROLE)
    assert actual == expected, (
        "月结闸门调用点变了：新增调用必须验证具体入口/预演/计划读取角色。"
        f"实际 {actual}，预期 {expected}")


def test_period_criterion_call_sites_frozen():
    actual = _call_sites(CRITERION)
    expected = _expected(CRITERION_CALLS_BY_ROLE)
    assert actual == expected, (
        "is_period_closed 出现冻结角色清单外的调用：普通写入必须使用统一日闸及实物观察，"
        f"期间域状态、原次及展示读取须明确核验。实际 {actual}，预期 {expected}")


def test_period_label_call_sites_frozen():
    actual = _call_sites(LABEL)
    expected = _expected(LABEL_CALLS_BY_ROLE)
    assert actual == expected, (
        "period_label 在统一闸与只读提示外不应自行拼期间文案。"
        f"实际 {actual}，预期 {expected}")


def test_asset_additional_dates_use_exact_resolved_plan_declaration():
    from commands.base import get_registered_commands
    from commands.confirmation import IRREVERSIBLE_COMMANDS
    from commands.impact_runtime import resolved_plan_fact_dates
    from commands.orders import CreateInvoiceWithFixedAsset
    from commands.fixed_asset_commands import ReverseFixedAssetPurchase

    # Additional verified certification/original acquisition dates must use
    # the locked plan, not a request date or a second home-grown gate. Freeze
    # the exact opted-in commands; other plans may include read-only dates.
    owners = {cls for cls in get_registered_commands()
              if cls.business_date_field is resolved_plan_fact_dates}
    assert owners == {CreateInvoiceWithFixedAsset, ReverseFixedAssetPurchase}
    # This callable requires a locked plan; a future pre-confirmation flow
    # must use an independently verified preflight date contract instead.
    assert all(cls.contract.confirmation is None for cls in owners)
    assert all(cls.__name__ not in IRREVERSIBLE_COMMANDS for cls in owners)


def test_resolved_plan_dates_never_fall_back_to_unresolved_request(command_session):
    from datetime import date
    import pytest
    from commands.base import dispatch
    from commands.fixed_asset_commands import ReverseFixedAssetPurchase
    from commands.impact_runtime import resolved_plan_fact_dates
    from errors import BusinessError, ErrorCode
    from models import Account, FixedAsset
    from models_finance import AccountMove
    from test_support.command_session import signed_in
    from tests.factories import ensure_default_account

    ensure_default_account(command_session, account_id=1)
    ensure_default_account(command_session, account_id=2, name="另一合成账", code="other")
    with signed_in(command_session, 1) as db:
        assert db.get(Account, 2).ledger_uid != db.get(Account, 1).ledger_uid
        before = (db.query(FixedAsset).count(), db.query(AccountMove).count())
        cmd = ReverseFixedAssetPurchase(account_id=1, operator="user", asset_id=1,
                                        reversal_date=date(2026, 7, 20))
        with pytest.raises(BusinessError) as error:
            resolved_plan_fact_dates(cmd, db)
        assert error.value.code is ErrorCode.RULE_VIOLATION
        assert error.value.data["violations"][0]["rule_id"] == "INVALID_IMPACT_PLAN"

        # The declaration is not an authorization source. The actual child
        # cannot enter standalone, or use the selected ledger to enter another.
        with pytest.raises(BusinessError) as no_parent:
            dispatch(cmd, db)
        assert no_parent.value.code is ErrorCode.VALIDATION_ERROR
        assert "真实完整红票同账父流程" in no_parent.value.data["details"]
        with pytest.raises(BusinessError) as foreign:
            dispatch(ReverseFixedAssetPurchase(account_id=2, operator="user", asset_id=1,
                                               reversal_date=date(2026, 7, 20)), db)
        assert foreign.value.code is ErrorCode.ACCOUNT_MISMATCH
        assert (db.query(FixedAsset).count(), db.query(AccountMove).count()) == before
