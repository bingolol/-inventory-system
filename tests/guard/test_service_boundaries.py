"""用实际 import-linter 验证服务层的正向、循环和反向依赖边界。"""
import importlib.util
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_checks():
    import sys
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    spec = importlib.util.spec_from_file_location("service_boundary_checks", ROOT / "scripts/pre_commit_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def service_repo(tmp_path, monkeypatch):
    checks = _load_checks()
    backend = tmp_path / "backend"
    for package in ("services", "commands", "routers", "handlers"):
        (backend / package).mkdir(parents=True)
        if package != "services":
            (backend / package / "__init__.py").write_text("", encoding="utf-8")
    (backend / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "mcp_server").mkdir()
    (tmp_path / "mcp_server/__init__.py").write_text("", encoding="utf-8")
    # 让外部别名与 backend.* 同时出现在依赖图中，和真实仓库一致。
    (backend / "entry_aliases.py").write_text(
        "import commands, routers, handlers, mcp_server, finance_integration, engine_bank, engine_bank_reconcile\n"
        "import backend.engine_bank, backend.engine_bank_reconcile\n",
        encoding="utf-8",
    )
    for name in ("finance_integration", "engine_bank", "engine_bank_reconcile"):
        (backend / f"{name}.py").write_text("", encoding="utf-8")
    (backend / "services/a.py").write_text("from services import b\n", encoding="utf-8")
    (backend / "services/b.py").write_text("", encoding="utf-8")
    for name in ("reconciliation_cash_checks", "reconciliation_settlement_checks", "reconciliation_bank_balances",
                 "reconciliation_order_checks", "reconciliation_receivables",
                 "reconciliation_payables", "reconciliation_funds",
                 "independent_reconciliation", "general_ledger_identity",
                 "report_trace_snapshot", "report_trace_sources", "report_trace_comparison",
                 "report_trace_rules", "report_trace", "bank_classification_source",
                 "bank_account_source", "bank_action_source", "bank_reconciliation_source",
                 "bank_statement_source", "reconciliation_inputs", "payment_entry", "receipt_entry", "repayment_facts"):
        (backend / "services" / f"{name}.py").write_text("", encoding="utf-8")
    config = tmp_path / ".importlinter-services"
    shutil.copy2(ROOT / ".importlinter-services", config)
    monkeypatch.setattr(checks, "ROOT", tmp_path)
    monkeypatch.setattr(checks, "BACKEND", backend)
    monkeypatch.setattr(checks, "_SERVICE_LINTER_CONFIG", config)
    monkeypatch.setattr(checks, "_IMPORT_LINTER_CONFIG", tmp_path / ".importlinter")
    return checks, backend, config


def test_service_boundaries_accept_directed_dependencies(service_repo):
    checks, _, _ = service_repo
    ok, detail = checks.check_service_boundaries(["backend/services/a.py"])
    assert ok, detail


def test_service_boundaries_reject_cycle_and_reverse_entrypoint(service_repo):
    checks, backend, _ = service_repo
    b = backend / "services/b.py"
    b.write_text("from services import a\n", encoding="utf-8")
    ok, detail = checks.check_service_boundaries(["backend/services/b.py"])
    assert not ok and "服务之间不得循环依赖" in detail
    b.write_text("import commands\n", encoding="utf-8")
    ok, detail = checks.check_service_boundaries(["backend/services/b.py"])
    assert not ok and "服务不得反向依赖命令和入口" in detail


def test_missing_service_contract_cannot_silently_pass(service_repo):
    checks, _, config = service_repo
    config.unlink()
    ok, detail = checks.check_service_boundaries(["backend/services/a.py"])
    assert not ok and "缺失" in detail


@pytest.mark.parametrize(("source", "target", "contract"), [
    ("reconciliation_receivables", "reconciliation_payables", "应收核对不得调用应付核对"),
    ("reconciliation_payables", "reconciliation_receivables", "应付核对不得调用应收核对"),
    ("reconciliation_cash_checks", "reconciliation_receivables", "资金与订单共用核对不得依赖具体往来业务"),
    ("reconciliation_order_checks", "reconciliation_funds", "资金核对规则不得反向调用编排"),
])
def test_fund_business_boundaries_reject_cross_calls(service_repo, source, target, contract):
    checks, backend, _ = service_repo
    (backend / "services" / f"{source}.py").write_text(
        f"from services.{target} import example\n", encoding="utf-8")
    ok, detail = checks.check_service_boundaries([f"backend/services/{source}.py"])
    assert not ok and contract in detail

@pytest.mark.parametrize(("source", "target", "contract"), [
    ("general_ledger_identity", "finance_integration", "总账身份读取不得依赖过账执行层"),
    ("general_ledger_identity", "backend.finance_integration", "总账身份读取不得依赖过账执行层"),
    ("report_trace_snapshot", "services.report_trace", "报表追溯子域不得反向依赖编排入口"),
    ("report_trace_rules", "services.report_trace_comparison", "快照与规则不得依赖来源链或历史比较"),
    ("report_trace_sources", "services.report_trace_comparison", "来源链与历史比较各自独立"),
    ("report_trace_comparison", "services.report_trace_sources", "历史比较不得依赖版本来源编排"),
    ("bank_classification_source", "finance_integration", "现金流分类事实不得调用银行命令或过账"),
    ("bank_classification_source", "backend.engine_bank", "现金流分类事实不得调用银行命令或过账"),
])
def test_new_named_service_boundaries_reject_actual_reverse_calls(service_repo, source, target, contract):
    checks, backend, _ = service_repo
    (backend / "services" / f"{source}.py").write_text(
        f"from {target} import example\n", encoding="utf-8")
    ok, detail = checks.check_service_boundaries([f"backend/services/{source}.py"])
    assert not ok and contract in detail


def test_named_service_boundaries_accept_existing_forward_direction(service_repo):
    checks, backend, _ = service_repo
    (backend / "services/report_trace.py").write_text(
        "from services import report_trace_snapshot, report_trace_sources, report_trace_comparison, report_trace_rules\n",
        encoding="utf-8",
    )
    (backend / "services/report_trace_comparison.py").write_text(
        "from services import report_trace_snapshot, report_trace_rules\n", encoding="utf-8",
    )
    (backend / "finance_integration.py").write_text(
        "from services import general_ledger_identity\n", encoding="utf-8",
    )
    ok, detail = checks.check_service_boundaries(["backend/services/report_trace.py"])
    assert ok, detail
