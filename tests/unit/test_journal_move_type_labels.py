"""Keep the UI's presentation catalog in sync with the types that can be stored."""
import ast
import json
from pathlib import Path

from enums import SOURCE_REF_TYPE_LABELS
from operation_result import EntityType


ROOT = Path(__file__).resolve().parents[2]
LABELS = json.loads(
    (ROOT / "frontend" / "src" / "constants" / "journalMoveTypeLabels.json").read_text(
        encoding="utf-8"
    )
)


def _assigned_dicts(tree):
    return {
        target.id: node.value
        for node in ast.walk(tree) if isinstance(node, ast.Assign)
        for target in node.targets if isinstance(target, ast.Name)
    }


def test_all_posted_and_legacy_voucher_types_have_distinct_chinese_labels():
    engine = _assigned_dicts(ast.parse((ROOT / "backend" / "services" / "journal_layout.py").read_text(
        encoding="utf-8"
    )))
    current = {
        EntityType[key.attr].value
        for name in ("TWO_LINE_VOUCHERS", "builders")
        for key in engine[name].keys
    }
    migration = ast.parse((ROOT / "backend" / "migrations" / "tax_222104.py").read_text(
        encoding="utf-8"
    ))
    legacy = {
        ast.literal_eval(keyword.value)
        for node in ast.walk(migration)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "AccountMove"
        for keyword in node.keywords if keyword.arg == "move_type"
    }
    assert legacy == {"manual"}
    assert set(LABELS) == current | legacy
    assert len(LABELS) == len(set(LABELS.values()))
    assert all(any("\u4e00" <= char <= "\u9fff" for char in text) for text in LABELS.values())


def test_shared_labels_match_source_vocabulary_where_meaning_is_the_same():
    # 凭证业务语义与来源标签重合时保持同词；银行入账可能是利息，项目凭证强调归集。
    exceptions = {EntityType.BANK_FEE_ENTRY.value, EntityType.PROJECT_COST_ENTRY.value}
    shared = (LABELS.keys() & SOURCE_REF_TYPE_LABELS.keys()) - exceptions
    assert {EntityType.SALE_ORDER.value, EntityType.VAT_TRANSFER_OUT.value} <= shared
    assert all(LABELS[code] == SOURCE_REF_TYPE_LABELS[code] for code in shared)
    assert LABELS[EntityType.PERSONAL_ADVANCE_REPAYMENT.value] == SOURCE_REF_TYPE_LABELS[
        EntityType.PERSONAL_ADVANCE_REPAY.value
    ]
