"""Policy is shared below the fact planner and assembler, never a reverse import."""
from __future__ import annotations

import ast
import inspect
from decimal import Decimal
from importlib.util import resolve_name

import pytest

from reports import trace_policy
from reports.cash_flow_lines import CASH_FLOW_ITEMS
from services import report_assembly, report_facts
from services.report_assembly import AmlLine, CashFlowFacts, DictFactSource, FlowEntry
from services.report_facts import FactBundle, MissingFactError, plan_request


REPORT = {
    "period_start": "2026-09-01", "period_end": "2026-09-30",
    "periods": {"year_start": "2026-01-01", "prior_year_start": "2025-01-01",
                "prior_year_end": "2025-12-31"},
}


def _import_paths(source, package):
    """Include local/deferred and relative imports, not just top-level imports."""
    paths = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            paths.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = resolve_name("." * node.level + module, package)
            paths.add(module)
            paths.update(f"{module}.{alias.name}" for alias in node.names)
    return paths


def test_report_policy_dependency_direction_and_public_symbol_identity():
    facts_imports = _import_paths(inspect.getsource(report_facts), "services")
    assembly_imports = _import_paths(inspect.getsource(report_assembly), "services")
    policy_imports = _import_paths(inspect.getsource(trace_policy), "reports")
    assert "services.report_assembly" not in facts_imports
    assert "services.report_facts" in assembly_imports
    assert "reports.trace_policy" in facts_imports and "reports.trace_policy" in assembly_imports
    assert policy_imports == {"reports.cash_flow_lines", "reports.cash_flow_lines.CF_NET_CODES"}
    for name in ("IS_COMPOSITE_KEYS", "cf_period", "cf_codes_for_row"):
        assert getattr(report_facts, name) is getattr(trace_policy, name)
        assert getattr(report_assembly, name) is getattr(trace_policy, name)
    assert report_assembly.IS_PROFIT_SIGNS is trace_policy.IS_PROFIT_SIGNS


def test_dependency_checker_detects_local_and_relative_reverse_imports():
    # Negative controls: hiding the old dependency within a function or under
    # a different spelling must not make the static boundary assertion green.
    for source in (
        "def plan():\n    from services.report_assembly import cf_period\n",
        "def plan():\n    from . import report_assembly as hidden\n",
        "def plan():\n    import services.report_assembly as hidden\n",
    ):
        assert "services.report_assembly" in _import_paths(source, "services")


def _expected_cash_codes(item):
    """Independent expected membership from official classifiable rows/activity."""
    if item.classifiable:
        return (item.code,)
    if item.code == "beginning_cash":
        return ()
    if item.code in ("ending_cash", "net_cash_flow"):
        return tuple(row.code for row in CASH_FLOW_ITEMS if row.classifiable)
    return tuple(row.code for row in CASH_FLOW_ITEMS if row.classifiable and row.activity == item.activity)


@pytest.mark.parametrize("column,window", [
    ("period_amount", ("2026-09-01", "2026-09-30")),
    ("cumulative_amount", ("2026-01-01", "2026-09-30")),
    ("prior_amount", ("2025-01-01", "2025-12-31")),
])
def test_all_cash_flow_rows_plan_and_assemble_same_sources(column, window):
    # Supply all real project-code shapes, even those not requested: both
    # planner selection and actual assembler filtering must be independently right.
    entries = tuple(FlowEntry(
        code=item.code, kind=report_assembly.CF_BANK_GROUP,
        ref_payload={"source_type": "bank_entry", "source_id": str(item.line_no)},
        txn_type="outflow" if item.display_negate else "inflow",
        amount=Decimal("10"), date=window[0], description=f"合成{item.code}原流水",
    ) for item in CASH_FLOW_ITEMS if item.classifiable)
    source = DictFactSource(cf_facts=CashFlowFacts(Decimal("20"), entries))
    for item in CASH_FLOW_ITEMS:
        row = {"line_no": item.line_no}
        request = plan_request(REPORT, "cash_flow_statement", row, column, None, None)
        expected = _expected_cash_codes(item)
        opening = item.code in ("beginning_cash", "ending_cash")
        assert (request.start, request.end) == window
        assert request.cf_codes == expected
        assert request.cf_include_opening is opening
        components = report_assembly.assemble_cash_flow(source.load(request), REPORT, row, column)
        refs = [ref["source_id"] for component in components for ref in component["sources"]]
        assert refs == [str(leaf.line_no) for leaf in CASH_FLOW_ITEMS if leaf.code in expected]
        gaps = [component for component in components if component.get("source_gap")]
        assert len(gaps) == int(opening)
        assert [gap["amount"] for gap in gaps] == (["20.00"] if opening else [])


def test_cash_policy_keeps_missing_window_and_missing_fact_distinct():
    report = {"period_start": "2026-09-01", "period_end": "2026-09-30"}
    row = {"line_no": 1}
    prior = plan_request(report, "cash_flow_statement", row, "prior_amount", None, None)
    assert (prior.start, prior.end) == (None, None)
    assert report_assembly.assemble_cash_flow(FactBundle(), report, row, "prior_amount") == []
    with pytest.raises(MissingFactError, match="cash_flow_facts"):
        report_assembly.assemble_cash_flow(FactBundle(), report, row, "period_amount")


# Explicit amounts and account codes provide an independent numeric oracle;
# expected sums are not obtained from the moved IS_PROFIT_SIGNS dictionary.
PROFIT_FACTS = (
    ("revenue", "6001", 100, True),
    ("cost_of_goods_sold", "6401", 10, False),
    ("tax_surcharges", "6403", 5, False),
    ("selling_expenses", "6602", 7, False),
    ("administrative_expenses", "6601", 11, False),
    ("financial_expenses", "6603", 3, False),
    ("non_operating_income", "6301", 6, True),
    ("non_operating_expense", "6711", 2, False),
    ("income_tax_expense", "6801", 4, False),
)


@pytest.mark.parametrize("line_no,count,expected", [(21, 6, 64), (30, 8, 68), (32, 9, 64)])
def test_composite_profit_planner_and_actual_signed_assembly(line_no, count, expected):
    lines = {}
    amounts = {}
    for identity, (key, account, amount, income) in enumerate(PROFIT_FACTS, start=1):
        value = Decimal(amount)
        lines[identity] = AmlLine(
            id=identity, debit=Decimal(0) if income else value,
            credit=value if income else Decimal(0), account_code=account,
            account_name=key, account_type=None, move_id=identity,
            move_date="2026-09-01", move_name=f"合成凭证{identity}",
        )
        amounts[key] = {identity: value}
    source = DictFactSource(lines_by_id=lines, pnl_amounts=amounts)
    row = {"line_no": line_no}
    request = plan_request(REPORT, "income_statement", row, "cumulative_amount", None, None)
    selected = PROFIT_FACTS[:count]
    assert request.pnl_keys == tuple(key for key, _account, _amount, _income in selected)
    components = report_assembly.assemble_trace_components(
        source.load(request), REPORT, "income_statement", row, "cumulative_amount",
        None, None, Decimal(expected),
    )
    assert {component["account_code"]: Decimal(component["amount"]) for component in components} == {
        account: Decimal(amount if income else -amount) for _key, account, amount, income in selected}
    assert report_assembly.trace_balance(Decimal(expected), components) == (Decimal(0), "complete")
    # Wrong expected amount must remain a visible discrepancy, not be adjusted
    # to fit the requested row, for each composite type.
    assert report_assembly.trace_balance(Decimal(expected + 1), components) == (Decimal(1), "partial")
