"""#179 历史量化（只读）：标了 paid 但累计净收款不足的销售单有几张、差额合计多少。

用法：
  python scripts/quantify_sale_settlement_gap.py --db <sqlite文件路径>
  python scripts/quantify_sale_settlement_gap.py --db <sqlite文件路径> --json

安全边界：
- 只用 SQLite 只读 URI（mode=ro）打开，并额外设 PRAGMA query_only=ON；不写任何行；
- 不经过 SQLAlchemy/ORM，避免导入应用时按默认配置打开生产库文件（红线：真实账本只读）；
- 只量化不改历史：已过账/已核销事实要留审计轨迹，历史订正须另立票据走审计/迁移脚本
  （默认 dry-run + 时间戳备份，含 -wal/-shm）。

口径来源：backend/services/receivable_status.py（净收款 = receipts 表按单据的 amount_l1 合计，
红冲负数行天然抵消；paid 判据是 净收款 >= SaleOrder.total_price_l1）。
本脚本用等价的只读 SQL 复算，是为了在不加载 ORM 的前提下审计真实账本，不是第二套业务规则。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from decimal import Decimal
from pathlib import Path

ZERO = Decimal("0.00")
PREVIEW_ROWS = 20

_QUERY = """
SELECT s.id,
       s.order_no,
       s.status,
       s.payment_status,
       s.total_price_l1,
       COALESCE((SELECT SUM(r.amount_l1) FROM receipts r
                 WHERE r.account_id = s.account_id
                   AND r.settled_entity_type = 'sale_order'
                   AND r.settled_entity_id = s.id), 0) AS received
FROM sale_orders s
WHERE s.payment_status = 'paid'
  AND s.status <> 'cancelled'
  AND COALESCE((SELECT SUM(r.amount_l1) FROM receipts r
                WHERE r.account_id = s.account_id
                  AND r.settled_entity_type = 'sale_order'
                  AND r.settled_entity_id = s.id), 0) < s.total_price_l1
ORDER BY s.id
"""


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(ZERO)


def open_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise SystemExit(f"账本文件不存在：{db_path}")
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def scan(db_path: Path) -> dict:
    """返回 {count, total_gap, rows:[{order_id, order_no, status, payment_status, total, received, gap}]}"""
    connection = open_readonly(db_path)
    try:
        rows = []
        for order_id, order_no, status, payment_status, total, received in connection.execute(_QUERY):
            total_money = _money(total)
            received_money = _money(received)
            rows.append({
                "order_id": order_id,
                "order_no": order_no,
                "status": status,
                "payment_status": payment_status,
                "total": str(total_money),
                "received": str(received_money),
                "gap": str((total_money - received_money).quantize(ZERO)),
                "never_received": received_money <= ZERO,
            })
    finally:
        connection.close()
    return {
        "count": len(rows),
        "total_gap": str(sum((Decimal(row["gap"]) for row in rows), ZERO).quantize(ZERO)),
        "never_received_count": sum(1 for row in rows if row["never_received"]),
        "rows": rows,
    }


def _report(result: dict) -> str:
    lines = [
        f"标记已收但累计净收款不足的销售单：{result['count']} 张，"
        f"差额合计 {result['total_gap']} 元"
        f"（其中从未收款的 {result['never_received_count']} 张）",
    ]
    if not result["rows"]:
        return "\n".join(lines)
    for row in result["rows"][:PREVIEW_ROWS]:
        lines.append(
            f"  销售单 #{row['order_id']} {row['order_no'] or ''}：应收 {row['total']}，"
            f"累计净收款 {row['received']}，少计 {row['gap']}"
        )
    remaining = len(result["rows"]) - PREVIEW_ROWS
    if remaining > 0:
        lines.append(f"  ……其余 {remaining} 条请用 --json 查看完整清单")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="销售单收款状态错标量化（只读，不改数据）")
    parser.add_argument("--db", required=True, type=Path, help="SQLite 账本文件路径")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()

    result = scan(args.db)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
