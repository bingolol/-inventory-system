"""Real independent evidence outputs must not depend on sibling display state."""
import ast
from dataclasses import FrozenInstanceError, fields
from datetime import date
from decimal import Decimal
from inspect import Parameter, signature
from pathlib import Path
from types import SimpleNamespace

import pytest
from domain.opening_entries import OPENING_CREDITS, OPENING_DEBITS
from services.reconciliation_evidence import (
    EVIDENCE_DIFFERENCE,
    EVIDENCE_MATCHED,
    EVIDENCE_UNCOVERED,
    ObjectEvidenceCollector,
    finalize_object_evidence,
)
from services.reconciliation_format import ITEM_DIFFERENCE, ITEM_PENDING
from services.reconciliation_funds import check_funds
from services.reconciliation_inventory import check_inventory
from services.reconciliation_opening import OpeningCheckInputs, check_opening
from services.reconciliation_types import SECTION_FUNDS
from services.reconciliation_views import (
    BankBalanceFacts,
    CashCheckFacts,
    OrderCheckFacts,
    PayableCheckFacts,
    ReceivableCheckFacts,
    SettlementCheckFacts,
)


def test_opening_amount_is_an_explicit_result_not_an_order_display_field():
    fields = {f"{field}_l1": Decimal("0") for _, field in (*OPENING_DEBITS, *OPENING_CREDITS)}
    fields.update(id=31, date_l1=date(2026, 1, 1), inventory_value_l1=Decimal("37.50"))
    opening = SimpleNamespace(**fields)
    inputs = OpeningCheckInputs(
        db=None, account_id=1, ledger_id=None, ledger_view={"account_id": 1},
        opening_balances=(opening,), bank_accounts=(), stock_moves=(),
        inventory_snapshot=None, bank_balance_snapshot=None, account_codes={},
        originals_by_source={}, lines_by_move={},
        effective_originals=lambda *_: [], voucher_views=lambda *_: [],
    )
    result = check_opening(inputs)
    assert result.unallocated_inventory_value == Decimal("37.50")
    assert result.section["rollforward"]["opening_inventory_unallocated_value"] == "37.50"
    rows = [row for row in result.section["items"] if row["category"] == "opening_amount_only"]
    assert len(rows) == 1 and rows[0]["status"] == ITEM_PENDING
    assert rows[0]["actual_value"] is None
    # Changing the display projection is not an independent numeric input.
    result.section["rollforward"]["opening_inventory_unallocated_value"] = "0.00"
    assert result.unallocated_inventory_value == Decimal("37.50")


def test_cross_domain_facts_are_required_inputs_not_implicit_context():
    inventory_args = signature(check_inventory).parameters
    assert inventory_args["unallocated_opening_value"].default is Parameter.empty
    assert inventory_args["unallocated_opening_value"].kind is Parameter.KEYWORD_ONLY
    assert "orders_section" not in inventory_args
    with pytest.raises(TypeError, match="unallocated_opening_value"):
        check_inventory(None)
    funds_args = signature(check_funds).parameters
    assert funds_args["purchase_return_coverage"].default is Parameter.empty
    assert funds_args["purchase_return_coverage"].kind is Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError, match="purchase_return_coverage"):
        check_funds(None)


def _collector():
    return ObjectEvidenceCollector(account_id=10, ledger_id=11, as_of=date(2026, 4, 30))


def _matched_ap(collector):
    collector.record(section=SECTION_FUNDS, category="gl_payable_balance",
                     source_document={"kind": "ledger", "id": 11},
                     outcome=EVIDENCE_MATCHED, expected=Decimal("50"), actual=Decimal("50"),
                     source_refs=[{"source_type": "purchase_order", "source_id": 25}],
                     scope="采购来源", balance_scope="purchase_sources_only")


@pytest.mark.parametrize("status", [ITEM_DIFFERENCE, ITEM_PENDING])
def test_final_cross_domain_conflict_invalidates_only_final_positive_evidence(status):
    funds = _collector()
    sibling = _collector()
    _matched_ap(funds)
    sibling.record(section="orders", category="order_voucher_amount",
                   source_document={"kind": "purchase_order", "id": 25},
                   outcome=EVIDENCE_DIFFERENCE, expected=Decimal("20"), actual=Decimal("30"))
    assert len(funds.rows) == len(sibling.rows) == 1
    unchanged = finalize_object_evidence(funds.rows, [])
    assert unchanged[0]["outcome"] == EVIDENCE_MATCHED
    same_source = {"category": "order_voucher_amount", "status": status,
                   "source_document": {"kind": "purchase_order", "id": 25}}
    unrelated = {**same_source, "source_document": {"kind": "purchase_order", "id": 26}}
    assert finalize_object_evidence(funds.rows, [unrelated])[0]["outcome"] == EVIDENCE_MATCHED
    merged = finalize_object_evidence((*sibling.rows, *funds.rows), [same_source])
    assert [row["outcome"] for row in merged] == [EVIDENCE_DIFFERENCE, EVIDENCE_UNCOVERED]
    assert merged[1]["account_id"] == 10 and merged[1]["as_of"] == "2026-04-30"
    assert funds.rows[0]["outcome"] == EVIDENCE_MATCHED  # domain result itself was not mutated
    # A separate party-level discrepancy must remain visible even if the
    # aggregate's raw source list does not name that supplier.
    party = {"category": "payable_by_supplier", "status": status, "source_document": {"kind": "supplier", "id": 99}}
    assert finalize_object_evidence(funds.rows, [party])[0]["outcome"] == EVIDENCE_UNCOVERED


DOMAIN_MODULES = frozenset({
    "independent_reconciliation", "reconciliation_opening", "reconciliation_orders",
    "reconciliation_inventory", "reconciliation_funds", "reconciliation_cash_flow",
})


def _domain_dependencies(source):
    result = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("services."):
            result.add(node.module.removeprefix("services."))
        elif isinstance(node, ast.Import):
            result.update(alias.name.removeprefix("services.") for alias in node.names
                          if alias.name.startswith("services."))
    return result & DOMAIN_MODULES


def test_each_domain_uses_shared_reads_not_sibling_business_or_composer():
    folder = Path(__file__).resolve().parents[2] / "backend" / "services"
    for name in sorted(DOMAIN_MODULES - {"independent_reconciliation"}):
        assert not _domain_dependencies((folder / f"{name}.py").read_text()), name
    # Negative control: the checker must see both direct and function-local reverse imports.
    assert _domain_dependencies("import services.independent_reconciliation as c") == {
        "independent_reconciliation"}
    assert _domain_dependencies("def f():\n from services.reconciliation_orders import check_orders") == {
        "reconciliation_orders"}
    assert not _domain_dependencies("from services.reconciliation_facts import ReconciliationFacts")


FUNDS_BOUNDARIES = {
    "reconciliation_funds": {
        "reconciliation_cash_checks", "reconciliation_bank_balances",
        "reconciliation_receivables", "reconciliation_payables",
    },
    "reconciliation_receivables": {"reconciliation_settlement_checks", "reconciliation_order_checks"},
    "reconciliation_payables": {"reconciliation_settlement_checks", "reconciliation_order_checks"},
    "reconciliation_cash_checks": set(),
    "reconciliation_settlement_checks": set(),
    "reconciliation_bank_balances": set(),
    "reconciliation_order_checks": set(),
}


def _funds_dependencies(source):
    modules = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            if node.module in ("services", "backend.services") or (node.level and not node.module):
                modules.update(f"services.{alias.name}" for alias in node.names)
            elif node.level and node.module:
                modules.add(f"services.{node.module}")
            elif node.module:
                modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return {
        name.removeprefix("backend.").removeprefix("services.")
        for name in modules
        if name.startswith(("services.", "backend.services."))
    } & FUNDS_BOUNDARIES.keys()


def test_fund_business_owners_have_explicit_one_way_dependencies():
    folder = Path(__file__).resolve().parents[2] / "backend" / "services"
    for name, expected in FUNDS_BOUNDARIES.items():
        assert _funds_dependencies((folder / f"{name}.py").read_text(encoding="utf-8")) == expected, name
    # Function-local and alternate package imports must not evade the boundary.
    assert _funds_dependencies(
        "def f():\n from backend.services.reconciliation_payables import check_payables"
    ) == {"reconciliation_payables"}
    assert _funds_dependencies("from services import reconciliation_payables") == {"reconciliation_payables"}
    assert _funds_dependencies("from .reconciliation_payables import check_payables") == {"reconciliation_payables"}


def _fact_reads(source):
    return {
        node.attr for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "ctx"
    }


@pytest.mark.parametrize(("owner", "view", "extra"), [
    ("cash_checks", CashCheckFacts, ()),
    ("bank_balances", BankBalanceFacts, ("bank_independent_evidence",)),
    ("settlement_checks", SettlementCheckFacts, ()),
    ("order_checks", OrderCheckFacts, ()),
    ("receivables", ReceivableCheckFacts, ()),
    ("payables", PayableCheckFacts, ()),
])
def test_fund_fact_views_expose_only_their_owners_actual_reads(owner, view, extra):
    folder = Path(__file__).resolve().parents[2] / "backend" / "services"
    reads = _fact_reads((folder / f"reconciliation_{owner}.py").read_text(encoding="utf-8"))
    for module in extra:
        reads |= _fact_reads((folder / f"{module}.py").read_text(encoding="utf-8"))
    declared = {field.name for field in fields(view)}
    assert declared == reads, (owner, "缺少", reads - declared, "越界暴露", declared - reads)
    source = SimpleNamespace(**{name: object() for name in declared})
    scoped = view.from_facts(source)
    assert all(getattr(scoped, name) is getattr(source, name) for name in declared)
    assert not hasattr(scoped, "unrelated_business")
    with pytest.raises(FrozenInstanceError):
        setattr(scoped, next(iter(declared)), None)
    with pytest.raises(AttributeError):
        view.from_facts(SimpleNamespace())


def test_receivables_and_payables_cannot_read_each_others_facts():
    def source(view):
        return SimpleNamespace(**{field.name: object() for field in fields(view)})

    receivables = ReceivableCheckFacts.from_facts(source(ReceivableCheckFacts))
    payables = PayableCheckFacts.from_facts(source(PayableCheckFacts))
    with pytest.raises(AttributeError):
        _ = receivables.purchase_orders
    with pytest.raises(AttributeError):
        _ = payables.sale_orders
    with pytest.raises(AssertionError):
        assert _fact_reads("def f(ctx): return ctx.purchase_orders") <= {
            field.name for field in fields(ReceivableCheckFacts)
        }
