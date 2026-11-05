"""#179 历史量化脚本回归（只跑临时账本文件，绝不碰真实库）。

覆盖：错标 paid 且累计净收款不足的单被点名、净收款为 0 的单归类「从未收款」、
已足额/partial/已取消的单不进清单、脚本连接只读（改不动一行）、缺文件直接拒绝。

这里的两张表只建脚本 SQL 用到的列（表名与列名照 backend/models.py 的
SaleOrder / Receipt 真相源写），断言的是 #179 的口径本身，不是全量 schema。
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "quantify_sale_settlement_gap.py"

_SCHEMA = """
CREATE TABLE sale_orders (
    id INTEGER PRIMARY KEY, account_id INTEGER, order_no TEXT, status TEXT,
    payment_status TEXT, total_price_l1 DECIMAL(12, 2)
);
CREATE TABLE receipts (
    id INTEGER PRIMARY KEY, account_id INTEGER, receipt_type TEXT,
    source_type TEXT, source_id INTEGER,
    settled_entity_type TEXT, settled_entity_id INTEGER,
    amount_l1 DECIMAL(12, 2)
);
"""

# (id, order_no, total, payment_status, status)
_ORDERS = [
    (1, "XS-179-A", "2345.67", "paid", "completed"),      # 只收了 1000 → 错标
    (2, "XS-179-B", "500.00", "paid", "completed"),       # 从未收款 → 错标
    (3, "XS-179-C", "800.00", "paid", "completed"),       # 收满 800 → 正常
    (4, "XS-179-D", "300.00", "partial", "completed"),    # 状态本就 partial → 不进清单
    (5, "XS-179-E", "100.00", "paid", "cancelled"),       # 已取消 → 不进清单
]
# (id, order_id, amount)
_RECEIPTS = [
    (1, 1, "1000.00"),
    (2, 1, "-5.00"),        # 红冲一笔 5 元，净收款 995
    (3, 3, "800.00"),
    (4, 4, "100.00"),
    (5, 5, "100.00"),
]


def _load_script():
    spec = importlib.util.spec_from_file_location("quantify_sale_settlement_gap", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ledger_db_file(tmp_path):
    """临时账本文件：五张销售单，只有前两张属于「标了 paid 但净收款不足」。"""
    path = tmp_path / "quantify_ledger.sqlite3"
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(_SCHEMA)
        connection.executemany(
            "INSERT INTO sale_orders (id, account_id, order_no, total_price_l1,"
            " payment_status, status) VALUES (?, 1, ?, ?, ?, ?)", _ORDERS)
        connection.executemany(
            "INSERT INTO receipts (id, account_id, receipt_type, settled_entity_type,"
            " settled_entity_id, amount_l1) VALUES (?, 1, 'sale', 'sale_order', ?, ?)",
            [(receipt_id, order_id, amount) for receipt_id, order_id, amount in _RECEIPTS])
        connection.commit()
    finally:
        connection.close()
    return path


def test_scan_lists_only_mislabeled_paid_orders(ledger_db_file):
    result = _load_script().scan(ledger_db_file)

    assert result["count"] == 2, result
    assert result["total_gap"] == "1850.67", result   # (2345.67-995.00) + 500.00
    assert result["never_received_count"] == 1, result
    assert [row["order_id"] for row in result["rows"]] == [1, 2], result

    partial = result["rows"][0]
    assert partial["total"] == "2345.67"
    assert partial["received"] == "995.00"            # 红冲行按净额抵掉
    assert partial["gap"] == "1350.67"


def test_report_text_is_chinese_and_shows_gap(ledger_db_file):
    script = _load_script()
    report = script._report(script.scan(ledger_db_file))

    assert "标记已收但累计净收款不足的销售单：2 张" in report
    assert "差额合计 1850.67 元" in report
    assert "payment_status" not in report  # 播报里不出现英文内部标识


def test_script_connection_is_read_only(ledger_db_file):
    """真实账本只能读：脚本打开的连接必须写不进任何一行（红线）。"""
    script = _load_script()
    connection = script.open_readonly(ledger_db_file)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE sale_orders SET payment_status = 'unpaid' WHERE id = 1")
    finally:
        connection.close()

    assert script.scan(ledger_db_file)["count"] == 2


def test_missing_ledger_file_is_rejected(tmp_path):
    with pytest.raises(SystemExit):
        _load_script().open_readonly(tmp_path / "不存在的账本.sqlite3")
