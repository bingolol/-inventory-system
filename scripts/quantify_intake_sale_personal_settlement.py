"""#184 历史量化（只读）：资料收件里有多少张销售单被标成"个人垫付结算"。

用法：
  python scripts/quantify_intake_sale_personal_settlement.py --db <sqlite文件路径>
  python scripts/quantify_intake_sale_personal_settlement.py --db <sqlite文件路径> --json

安全边界：
- 只用 SQLite 只读 URI（mode=ro）打开，并额外设 PRAGMA query_only=ON；不写任何行；
- 不经过 SQLAlchemy/ORM，避免导入应用时按默认配置打开生产库文件（红线：真实账本只读）；
- 只量化不改历史：这条组合在保存事实这一步已被拒绝（#184），历史行只作审计参考。

口径来源：backend/enums.py 的 INTAKE_FORBIDDEN_SETTLEMENT_COMBINATIONS。
本脚本自己解析 facts JSON，是为了在不加载 ORM 的前提下审计真实账本，不是第二套业务规则。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from decimal import Decimal
from pathlib import Path

ZERO = Decimal("0.00")
PREVIEW_ROWS = 20
TABLE = "intake_businesses"
COLUMNS = ("intake_id", "revision", "status", "facts")


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(ZERO)


def open_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise SystemExit(f"账本文件不存在：{db_path}")
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _facts_of(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if raw is None or raw == "":
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def scan(db_path: Path) -> dict:
    """返回 {count, booked_count, total_amount_with_tax, rows:[...]}，rows 只含被禁组合。"""
    connection = open_readonly(db_path)
    try:
        stored = {row[1] for row in connection.execute(f"PRAGMA table_info({TABLE})")}
        if not stored:
            raise SystemExit(f"账本里没有 {TABLE} 表，无法量化")
        missing = [name for name in COLUMNS if name not in stored]
        if missing:
            raise SystemExit(f"{TABLE} 表缺少列 {missing}，请先核对账本结构")
        rows = []
        for intake_id, revision, status, facts_raw in connection.execute(
                f"SELECT {', '.join(COLUMNS)} FROM {TABLE} ORDER BY intake_id"):
            facts = _facts_of(facts_raw)
            if (facts.get("business_kind"), facts.get("settlement")) != ("sale", "personal"):
                continue
            rows.append({
                "intake_id": intake_id,
                "revision": revision,
                "status": status,
                "amount_with_tax": str(_money(facts.get("amount_with_tax"))),
                "settlement_amount": str(_money(facts.get("settlement_amount"))),
                "advancer_name": facts.get("advancer_name") or "",
            })
    finally:
        connection.close()
    return {
        "count": len(rows),
        "booked_count": sum(1 for row in rows if row["status"] == "executed"),
        "total_amount_with_tax": str(sum((Decimal(row["amount_with_tax"]) for row in rows), ZERO).quantize(ZERO)),
        "rows": rows,
    }


def _report(result: dict) -> str:
    lines = [
        f"标成个人垫付结算的销售资料收件：{result['count']} 条，"
        f"含税金额合计 {result['total_amount_with_tax']} 元"
        f"（其中已执行入账 {result['booked_count']} 条）",
    ]
    if not result["rows"]:
        return "\n".join(lines)
    for row in result["rows"][:PREVIEW_ROWS]:
        lines.append(
            f"  资料收件 #{row['intake_id']}（确认版本 {row['revision']}，状态 {row['status']}）："
            f"含税 {row['amount_with_tax']} 元，填写收付款 {row['settlement_amount']} 元，"
            f"垫付人 {row['advancer_name'] or '未填'}"
        )
    remaining = len(result["rows"]) - PREVIEW_ROWS
    if remaining > 0:
        lines.append(f"  ……其余 {remaining} 条请用 --json 查看完整清单")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="销售资料收件误标个人垫付的量化（只读，不改数据）")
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
