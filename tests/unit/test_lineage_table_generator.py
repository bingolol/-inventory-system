"""全链路血缘追溯表生成脚本与落盘产物回归测试"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = REPO_ROOT / "scripts" / "generate_lineage_table.py"
_spec = importlib.util.spec_from_file_location("generate_lineage_table", _SCRIPT)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def test_lineage_health_reports_real_error_and_unknown_severities():
    data = gen.collect_all()
    data["field_lineage"]["violations"] = [
        {"code": "TS02", "severity": "ERROR", "field": "Synthetic.value", "message": "错误"},
        {"code": "TS04", "severity": "WARNING", "field": "Synthetic.other", "message": "警告"},
        {"code": "NEW", "severity": "UNKNOWN", "field": "Synthetic.new", "message": "未知"},
    ]
    assert gen.lineage_health(data["field_lineage"]["violations"]) == (1, 1, 1)
    md, html = gen.render_markdown(data), gen.render_html(data)
    assert "1 ERROR，1 WARNING，1 其他" in md
    assert "1 ERROR · 1 WARNING · 1 其他" in html
    assert "阻断，须修复后复验" in md
    assert "不自动视为已确认" in md


def test_collect_all_structure_and_completeness():
    data = gen.collect_all()
    fl = data["field_lineage"]
    fin = data["financial_reports"]
    tax = data["tax_declarations"]

    # 1. 字段血缘零 ERROR，TS04 维持已登记集合
    errors = [v for v in fl["violations"] if v["severity"] == "ERROR"]
    assert not errors, f"血缘存在 ERROR 级违规: {errors}"
    assert {v["field"] for v in fl["violations"]} == {
        "BankAccount.balance_l4",
        "BankTransaction.balance_after_l4",
    }

    # 2. 抽查本次补齐的关键写入入口均已入表
    by_field = {f["field"]: f for f in fl["fields"]}
    assert "VATDeclaration.output_tax_special_l1" in by_field
    assert any(
        "DeclareVATHandler.handle" in w["func"]
        for w in by_field["VATDeclaration.output_tax_special_l1"]["writers"]
    )
    assert any(
        "InventoryEngine.adjust_value" in w["func"]
        for w in by_field["StockMove.total_cost_l2"]["writers"]
    )
    depreciation_writers = {
        w["func"] for w in by_field["FixedAsset.accumulated_depreciation_l4"]["writers"]
    }
    assert any("FixedAssetEngine.record_depreciation" in fn for fn in depreciation_writers)
    assert any("FixedAssetEngine.record_disposal" in fn for fn in depreciation_writers)
    # 反折旧尚未开放，只能拒绝，不能被登记为累计折旧的写入方。
    assert not any("ReverseDepreciationHandler.handle" in fn for fn in depreciation_writers)
    assert any(
        "reverse_single_receipt" in w["func"]
        for w in by_field["Receipt.amount_l1"]["writers"]
    )
    assert any(
        "reverse_single_payment" in w["func"]
        for w in by_field["Payment.withholding_tax_amount_l1"]["writers"]
    )
    assert any(
        "create_account" in w["func"]
        for w in by_field["Account.urban_tax_rate_tier_l3"]["writers"]
    )
    assert any(
        "record_type_change" in w["func"]
        for w in by_field["TaxpayerTypeHistory.taxpayer_type_l3"]["writers"]
    )
    assert any(
        "record_linked_advance" in w["func"]
        for w in by_field["PersonalAdvance.amount_l2"]["writers"]
    )

    # 3. 财务报表行数与唯一真相源 cwbb_lines 严格对齐，且无未识别科目/DSL 键
    from reports.cwbb_lines import (
        CWBB_BALANCE_SHEET_LINES,
        CWBB_CASH_FLOW_LINES,
        CWBB_INCOME_STATEMENT_LINES,
    )
    assert len(fin["balance_sheet"]) == len(CWBB_BALANCE_SHEET_LINES)
    assert len(fin["income_statement"]) == len(CWBB_INCOME_STATEMENT_LINES)
    assert len(fin["cash_flow"]) == len(CWBB_CASH_FLOW_LINES)
    for row in fin["all_rows"]:
        assert "未在 DSL 定义" not in row["formula"], f"未知 DSL 键: {row}"
        assert not any("（子科目/未建账）" in s for s in row["subjects"]), f"未命名科目: {row}"

    funds = next(r for r in fin["balance_sheet"] if "monetary_funds" in r["dsl_keys"])
    for key in ("beginning_cash", "ending_cash"):
        row = next(r for r in fin["cash_flow"] if key in r["dsl_keys"])
        assert funds["subjects"] and set(funds["subjects"]) <= set(row["subjects"])
        assert set(funds["tables_fields"]) <= set(row["tables_fields"])
        assert "OpeningBalance.monetary_funds" not in row["formula"]

    # 4. 2027 新版增值税主表与 vat_form_2027 同源
    from policy.vat_form_2027 import COLUMN_GENERAL, KNOWN_GAPS, MAIN_FORM_ROWS
    assert [r["row_no"] for r in tax["vat_2027"]] == list(MAIN_FORM_ROWS)
    for (row_code, col), _reason in KNOWN_GAPS.items():
        if col == COLUMN_GENERAL:
            matched = next(r for r in tax["vat_2027"] if r["row_no"] == row_code)
            assert "缺口" in matched["status"], f"{row_code} 应标注结构性缺口"

    # 5. 双向链接：核心字段反查到报表/税务行
    assert by_field["Invoice.tax_amount_l1"]["report_refs"]
    assert by_field["FixedAsset.original_value_l1"]["report_refs"]
    assert by_field["AccountMoveLine.debit_l2"]["report_refs"]


def test_committed_markdown_and_html_match_code():
    data = gen.collect_all()
    expected_md = gen.render_markdown(data)
    expected_html = gen.render_html(data)

    md_path = REPO_ROOT / "docs/架构/血缘追溯表.md"
    html_path = REPO_ROOT / "docs/架构/血缘追溯表.html"

    assert md_path.exists(), "缺少落盘文件 docs/架构/血缘追溯表.md"
    assert html_path.exists(), "缺少落盘文件 docs/架构/血缘追溯表.html"

    assert md_path.read_text(encoding="utf-8") == expected_md, (
        "docs/架构/血缘追溯表.md 与当前代码不一致，请运行 python scripts/generate_lineage_table.py"
    )
    assert html_path.read_text(encoding="utf-8") == expected_html, (
        "docs/架构/血缘追溯表.html 与当前代码不一致，请运行 python scripts/generate_lineage_table.py"
    )

    # 验证 HTML 内嵌 JSON 可无损解析
    m = re.search(r"const DATA = (\{.*?\});\n", expected_html, re.S)
    assert m, "HTML 中未找到内嵌 DATA JSON"
    parsed = json.loads(m.group(1).replace("<\\/", "</"))
    assert len(parsed["field_lineage"]["fields"]) == len(data["field_lineage"]["fields"])
    assert len(parsed["financial_reports"]["all_rows"]) == len(data["financial_reports"]["all_rows"])
    assert len(parsed["tax_declarations"]["all_rows"]) == len(data["tax_declarations"]["all_rows"])
