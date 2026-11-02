"""#184 历史量化脚本回归（只跑临时账本文件，绝不碰真实库）。

覆盖：只点名"销售 + 个人垫付"的组合行、采购侧同值不进清单、金额合计、
已执行条数单独计、脚本连接只读（改不动一行）、缺表缺列直接拒绝。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "quantify_intake_sale_personal_settlement.py"

_SCHEMA = """
CREATE TABLE intake_businesses (
    id INTEGER PRIMARY KEY, intake_id INTEGER, revision INTEGER,
    status TEXT, facts TEXT
);
"""

# (intake_id, revision, status, facts)
_ROWS = [
    (11, 3, "draft", {"business_kind": "sale", "settlement": "personal",
                      "amount_with_tax": "113.00", "settlement_amount": "113.00",
                      "advancer_name": "虚构垫付人"}),
    (12, 1, "failed", {"business_kind": "sale", "settlement": "personal",
                       "amount_with_tax": "200.50"}),
    (13, 2, "executed", {"business_kind": "sale", "settlement": "personal",
                         "amount_with_tax": "1000.00", "settlement_amount": "1000.00"}),
    (14, 4, "draft", {"business_kind": "purchase", "settlement": "personal",
                      "amount_with_tax": "113.00"}),      # 采购侧合法，不进清单
    (15, 1, "draft", {"business_kind": "sale", "settlement": "company",
                      "amount_with_tax": "113.00"}),      # 销售走公司账户，不进清单
    (16, 1, "draft", {}),                                   # 事实为空
    (17, 1, "draft", "不是JSON"),                            # 脏数据不能把脚本炸掉
]


def _load_script():
    spec = importlib.util.spec_from_file_location("quantify_intake_sale_personal_settlement", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ledger_db_file(tmp_path):
    path = tmp_path / "intake_combination_ledger.sqlite3"
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(_SCHEMA)
        connection.executemany(
            "INSERT INTO intake_businesses (intake_id, revision, status, facts) VALUES (?, ?, ?, ?)",
            [(intake_id, revision, status, json.dumps(facts, ensure_ascii=False))
             for intake_id, revision, status, facts in _ROWS])
        connection.commit()
    finally:
        connection.close()
    return path


def test_scan_lists_only_sale_with_personal_advance(ledger_db_file):
    result = _load_script().scan(ledger_db_file)

    assert result["count"] == 3, result
    assert [row["intake_id"] for row in result["rows"]] == [11, 12, 13], result
    assert result["total_amount_with_tax"] == "1313.50", result
    assert result["booked_count"] == 1                      # 只有 #13 状态是 executed
    assert result["rows"][1]["amount_with_tax"] == "200.50"
    assert result["rows"][1]["settlement_amount"] == "0.00"  # 没填收付款金额按 0 播报


def test_report_text_is_chinese_and_counts_booked_rows(ledger_db_file):
    script = _load_script()
    report = script._report(script.scan(ledger_db_file))

    assert "标成个人垫付结算的销售资料收件：3 条" in report
    assert "含税金额合计 1313.50 元" in report
    assert "已执行入账 1 条" in report
    assert "business_kind" not in report                    # 播报里不出现英文内部标识


def test_intake_scan_connection_is_read_only(ledger_db_file):
    """真实账本只能读：脚本打开的连接必须写不进任何一行（红线）。"""
    script = _load_script()
    connection = script.open_readonly(ledger_db_file)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM intake_businesses WHERE intake_id = 11")
    finally:
        connection.close()

    assert script.scan(ledger_db_file)["count"] == 3


def test_intake_scan_missing_ledger_rejected(tmp_path):
    with pytest.raises(SystemExit):
        _load_script().open_readonly(tmp_path / "不存在的账本.sqlite3")


def test_intake_scan_missing_table_rejected(tmp_path):
    path = tmp_path / "空账本.sqlite3"
    sqlite3.connect(str(path)).close()

    with pytest.raises(SystemExit, match="intake_businesses"):
        _load_script().scan(path)
