"""#179 历史量化脚本回归（只跑临时账本，绝不碰真实库）。

覆盖：错标 paid 且累计净收款不足的单被点名、净收款为 0 的单归类「从未收款」、
已足额/部分状态/已取消的单不进清单、脚本连接只读（改不动一行）。
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from database import Base

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "quantify_sale_settlement_gap.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("quantify_sale_settlement_gap", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _order_row(order_id, order_no, total, payment_status, status):
    return {
        "id": order_id, "no": order_no, "total": str(total),
        "payment_status": payment_status, "status": status,
    }


def _receipt_row(receipt_id, order_id, amount):
    return {"id": receipt_id, "order_id": order_id, "amount": str(amount)}


@pytest.fixture
def ledger_path(tmp_path):
    """临时账本：五张销售单，只有前两张属于「标了 paid 但净收款不足」。"""
    path = tmp_path / "quantify_ledger.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(bind=engine)
    orders = [
        _order_row(1, "XS-179-A", "2345.67", "paid", "completed"),
        _order_row(2, "XS-179-B", "500.00", "paid", "completed"),
        _order_row(3, "XS-179-C", "800.00", "paid", "completed"),
        _order_row(4, "XS-179-D", "300.00", "partial", "completed"),
        _order_row(5, "XS-179-E", "100.00", "paid", "cancelled"),
    ]
    receipts = [
        _receipt_row(1, 1, "1000.00"),
        _receipt_row(3, 3, "800.00"),
        _receipt_row(4, 4, "100.00"),
    ]
    with engine.begin() as conn:
        for order in orders:
            conn.execute(text(
                "INSERT INTO sale_orders (id, account_id, order_no, total_price_l1,"
                " tax_amount_l1, has_invoice_l1, payment_status, status, order_type,"
                " sale_date_l1)"
                " VALUES (:id, 1, :no, :total, 0, 1, :payment_status, :status,"
                " 'retail', '2026-07-10 00:00:00')"
            ), order)
        for receipt in receipts:
            conn.execute(text(
                "INSERT INTO receipts (id, account_id, receipt_type,"
                " related_entity_type, related_entity_id, amount_l1, receipt_method,"
                " receipt_date_l1, description)"
                " VALUES (:id, 1, 'sale', 'sale_order', :order_id, :amount, 'company',"
                " '2026-07-20 00:00:00', '虚构量化收款')"
            ), receipt)
    engine.dispose()
    return path


def test_scan_lists_only_mislabeled_paid_orders(ledger_path):
    result = _load_script().scan(ledger_path)

    assert result["count"] == 2, result
    assert result["total_gap"] == "1845.67", result
    assert result["never_received_count"] == 1, result
    assert [row["order_id"] for row in result["rows"]] == [1, 2], result

    partial = result["rows"][0]
    assert partial["total"] == "2345.67"
    assert partial["received"] == "1000.00"
    assert partial["gap"] == "1345.67"


def test_report_text_is_chinese_and_shows_gap(ledger_path):
    script = _load_script()
    report = script._report(script.scan(ledger_path))

    assert "标记已收但累计净收款不足的销售单：2 张" in report
    assert "差额合计 1845.67 元" in report
    assert "payment_status" not in report  # 界面/播报不出现英文内部标识


def test_script_connection_is_read_only(ledger_path):
    """真实账本只能读：脚本打开的连接必须写不进任何一行（红线）。"""
    script = _load_script()
    connection = script.open_readonly(ledger_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE sale_orders SET payment_status = 'unpaid' WHERE id = 1")
    finally:
        connection.close()

    assert script.scan(ledger_path)["count"] == 2


def test_missing_ledger_file_is_rejected(tmp_path):
    with pytest.raises(SystemExit):
        _load_script().open_readonly(tmp_path / "不存在的账本.db")
