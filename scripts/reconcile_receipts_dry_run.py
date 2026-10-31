"""收款补核销只读预演（dry-run）。

用法：
    python scripts/reconcile_receipts_dry_run.py --db <sqlite路径>
    python scripts/reconcile_receipts_dry_run.py --db <sqlite路径> --json
    python scripts/reconcile_receipts_dry_run.py --db <sqlite路径> --confirmations <确认清单.json>

安全边界：
- 以 SQLite 只读 URI 打开目标库并设置 PRAGMA query_only=ON，不写核销记录、不改凭证；
- 只输出逐笔建议与确认状态；真正执行须另行确认后走业务命令；
- 回退使用 ReceivableEngine.unreconcile_records 定向撤销核销记录，不冲销凭证。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from models_finance import Ledger  # noqa: E402
from services.receivable_reconciliation_plan import (  # noqa: E402
    PLAN_ALREADY_SETTLED,
    PLAN_CONFIRMED,
    PLAN_PARTIALLY_CONFIRMED,
    PLAN_PENDING_AMBIGUOUS,
    PLAN_PENDING_LINKED_TARGET_NOT_OPEN,
    PLAN_PENDING_NO_CANDIDATE,
    PLAN_PENDING_USER,
    PLAN_PROPOSED,
    PLAN_REJECTED,
    PLAN_SKIPPED_MISSING_DOC,
    PLAN_SKIPPED_NO_PARTNER,
    PLAN_SKIPPED_NO_RECEIVABLE_LINE,
    PLAN_SKIPPED_REVERSAL,
    build_receipt_reconciliation_plan,
)

STATUS_LABELS = {
    PLAN_PROPOSED: "待确认",
    PLAN_CONFIRMED: "已确认",
    PLAN_PARTIALLY_CONFIRMED: "部分确认",
    PLAN_REJECTED: "已拒绝",
    PLAN_PENDING_USER: "待用户处理",
    PLAN_PENDING_AMBIGUOUS: "待核（多候选）",
    PLAN_PENDING_LINKED_TARGET_NOT_OPEN: "待核（关联单无未结）",
    PLAN_PENDING_NO_CANDIDATE: "待核（无候选）",
    PLAN_ALREADY_SETTLED: "已核销",
    PLAN_SKIPPED_REVERSAL: "跳过（冲红凭证）",
    PLAN_SKIPPED_MISSING_DOC: "跳过（缺少收款单）",
    PLAN_SKIPPED_NO_PARTNER: "跳过（缺少往来对象）",
    PLAN_SKIPPED_NO_RECEIVABLE_LINE: "跳过（无应收行）",
}

BASIS_LABELS = {
    "linked_sale_order": "关联销售单",
    "same_customer_same_amount": "同客户同金额",
    "single_candidate": "唯一候选",
    "business_date_fifo": "业务日期顺延",
}

CONFIDENCE_LABELS = {
    "high": "高",
    "medium": "中",
    "low": "低",
}


@contextmanager
def open_readonly_session(db_path: str):
    """只读打开任意 SQLite 账本；连接层再设 query_only 防止误写。"""
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"数据库不存在：{path}")
    uri = path.as_uri() + "?mode=ro"

    def connect():
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only=ON")
        return connection

    engine = create_engine("sqlite://", creator=connect, poolclass=NullPool)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def load_confirmations(path: str | None) -> list[dict]:
    """读取确认清单；兼容顶层列表或 {decisions:[...]} 两种格式。"""
    if not path:
        return []
    file_path = Path(path).expanduser().resolve()
    if not file_path.is_file():
        raise SystemExit(f"确认清单不存在：{file_path}")
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"确认清单读取失败：{exc}") from exc
    if isinstance(payload, dict):
        decisions = payload.get("decisions")
    else:
        decisions = payload
    if not isinstance(decisions, list):
        raise SystemExit("确认清单必须是数组，或包含 decisions 数组")
    for index, decision in enumerate(decisions, start=1):
        if not isinstance(decision, dict):
            raise SystemExit(f"确认清单第 {index} 条不是对象")
        if decision.get("receipt_id") is None:
            raise SystemExit(f"确认清单第 {index} 条缺少 receipt_id")
        for key in ("receipt_id", "sale_order_id", "candidate_move_id"):
            if decision.get(key) is None:
                continue
            try:
                int(decision[key])
            except (TypeError, ValueError) as exc:
                raise SystemExit(f"确认清单第 {index} 条 {key} 必须是整数") from exc
        action = decision.get("action", "confirm")
        if action not in ("confirm", "reject", "keep_pending"):
            raise SystemExit(f"确认清单第 {index} 条 action 不合法")
        if decision.get("sale_order_id") is None and decision.get("candidate_move_id") is None:
            raise SystemExit(
                f"确认清单第 {index} 条必须给出 sale_order_id 或 candidate_move_id"
            )
        if action == "confirm":
            if not decision.get("confirmed_by") or not decision.get("confirmed_at"):
                raise SystemExit(f"确认清单第 {index} 条缺少确认人或确认时间")
            if not decision.get("evidence"):
                raise SystemExit(f"确认清单第 {index} 条缺少依据")
        if decision.get("amount") is not None:
            try:
                amount = Decimal(str(decision["amount"]))
            except (InvalidOperation, ValueError) as exc:
                raise SystemExit(f"确认清单第 {index} 条金额不合法") from exc
            if not amount.is_finite() or amount <= 0:
                raise SystemExit(f"确认清单第 {index} 条金额必须是正数")
    return decisions


def resolve_ledger_id(db: Session, ledger_id: int | None) -> int:
    """未指定时自动识别唯一账本；多个账本必须显式指定。"""
    rows = db.query(Ledger.id, Ledger.code, Ledger.name).order_by(Ledger.id.asc()).all()
    if not rows:
        raise SystemExit("账本不存在")
    if ledger_id is not None:
        if ledger_id not in {row.id for row in rows}:
            raise SystemExit(f"账本不存在：{ledger_id}")
        return ledger_id
    if len(rows) == 1:
        return rows[0].id
    choices = "；".join(f"{row.id}={row.code}" for row in rows)
    raise SystemExit(f"存在多个账本，请用 --ledger-id 指定（{choices}）")


def _money_text(value) -> str:
    return str(Decimal(str(value or 0)).quantize(Decimal("0.01")))


def print_table(plan) -> None:
    """按收款逐笔输出建议；只打印，不写库。"""
    print(f"账本 {plan.ledger_id}  截止 {plan.as_of.isoformat()}  建议合计 {_money_text(plan.total_proposed)} 元")
    print(f"建议哈希 {plan.plan_hash}")
    for receipt in plan.receipts:
        status = STATUS_LABELS.get(receipt.status, receipt.status)
        flags = f"  标记：{'、'.join(receipt.flags)}" if receipt.flags else ""
        customer_label = receipt.partner_name or receipt.partner_id or "无"
        print(
            f"\n收款 #{receipt.receipt_id}  凭证 {receipt.receipt_move_name}"
            f"  业务日期 {receipt.receipt_date.isoformat()}"
            f"  金额 {_money_text(receipt.receipt_amount)}"
            f"  应收余额 {_money_text(receipt.receipt_residual)}"
            f"  客户 {customer_label}"
            f"  状态 {status}{flags}"
        )
        if receipt.linked_sale_order_id is not None:
            print(
                f"  暂关联：销售单 {receipt.linked_sale_order_no or receipt.linked_sale_order_id}"
                f" / 发票 {receipt.linked_invoice_no or '无'}"
            )
        for allocation in receipt.allocations:
            basis = BASIS_LABELS.get(allocation.basis, allocation.basis)
            confidence = CONFIDENCE_LABELS.get(allocation.confidence, allocation.confidence)
            allocation_status = STATUS_LABELS.get(allocation.status, allocation.status)
            flags = f"  标记：{'、'.join(allocation.flags)}" if allocation.flags else ""
            print(
                f"  建议：销售单 {allocation.sale_order_no or allocation.sale_order_id}"
                f" / 发票 {allocation.invoice_no or '无'}"
                f"  核销 {_money_text(allocation.amount)}"
                f"  依据 {basis}  置信 {confidence}  状态 {allocation_status}{flags}"
            )
        if receipt.unapplied_amount > 0:
            print(f"  未分摊：{_money_text(receipt.unapplied_amount)} 元（保留为预收/待核）")
        for note in receipt.notes:
            print(f"  说明：{note}")
        if not receipt.allocations and receipt.candidates:
            names = "、".join(
                candidate.sale_order_no or str(candidate.move_id)
                for candidate in receipt.candidates
            )
            print(f"  候选：{names}")
    print("\n汇总：")
    for status, label in STATUS_LABELS.items():
        count = plan.summary.get(status, 0)
        if count:
            print(f"  {label}: {count}")
    if plan.total_unapplied > 0:
        print(f"  未分摊合计: {_money_text(plan.total_unapplied)} 元")
    for note in plan.notes:
        print(f"  说明：{note}")


def main() -> int:
    parser = argparse.ArgumentParser(description="收款补核销只读预演（不写数据库）")
    parser.add_argument("--db", required=True, help="SQLite 账本路径")
    parser.add_argument("--ledger-id", type=int, help="账本 ID；只有一个账本时可省略")
    parser.add_argument("--as-of", type=date.fromisoformat, help="截止日期 YYYY-MM-DD；默认库内最新凭证日期")
    parser.add_argument("--confirmations", help="确认清单 JSON 路径（只读输入）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    confirmations = load_confirmations(args.confirmations)
    with open_readonly_session(args.db) as db:
        ledger_id = resolve_ledger_id(db, args.ledger_id)
        plan = build_receipt_reconciliation_plan(
            db, ledger_id, as_of=args.as_of, confirmations=confirmations,
        )
        if db.new or db.dirty or db.deleted:
            raise SystemExit("预演过程中出现未预期的写操作，已中止")
    if args.json:
        print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
    else:
        print_table(plan)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
