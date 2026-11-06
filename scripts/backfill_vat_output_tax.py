"""审计/回填历史增值税申报的 output_tax_l1（默认只读，--apply 才写入）。

按开发规范 AP-22 的一次性迁移例外放在 scripts/，执行完成后删除；不要把它
接进启动流程。运行前先停止后端实例，--apply 会先备份数据库，再逐行写
operation_logs 审计记录。

用法：
  python scripts/backfill_vat_output_tax.py
  python scripts/backfill_vat_output_tax.py --account-id 1
  python scripts/backfill_vat_output_tax.py --apply
"""
import argparse
import contextlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def main() -> int:
    parser = argparse.ArgumentParser(description="历史增值税申报 output_tax_l1 回填")
    parser.add_argument("--account-id", type=int, default=None, help="只处理指定账本")
    parser.add_argument("--apply", action="store_true", help="实际写入（默认只审计）")
    parser.add_argument("--confirm-row", action="append", default=[], type=int,
                        metavar="ID",
                        help="逐行确认：把计划里要回填的申报记录 id 显式确认，可重复。"
                             "--apply 时必须对**每一行**都确认，不接受整表一键确认")
    args = parser.parse_args()

    import database
    from migrations.vat_output_tax_backfill import apply_backfill, plan_backfill

    db_path = Path(database.DB_PATH)
    backup = None
    if args.apply and not db_path.exists():
        print(json.dumps(
            {"mode": "apply", "error": f"数据库文件不存在：{db_path}"},
            ensure_ascii=False,
        ))
        return 1

    # 只有 --apply 才补 output_tax_semantics 列；--check 保持只读
    if args.apply:
        with contextlib.redirect_stdout(sys.stderr):
            database.init_db()
    db = database.SessionLocal()
    try:
        plan = plan_backfill(db, args.account_id)
        summary = dict(Counter(item["status"] for item in plan))
        output = {
            "mode": "apply" if args.apply else "check",
            "summary": summary,
            "items": plan,
        }
        if args.apply:
            # 人证关口（AP-29）：output_tax_l1 是金额列，目标值合法只证明「这个值对」，
            # 不证明「这几条申报是人看过要回填的」。逐行确认到记录 id 粒度，
            # 缺一行就拒写。**关口在备份之前**：拒写时不产生备份文件、不写任何金额。
            # （init_db 已在上面跑过，它只补 output_tax_semantics 列结构、不改数据）
            # 只有 status == "diff" 的行会被 apply_backfill 真正写入；
            # unchanged 不动、no_invoices 跳过，不需要确认。
            pending_ids = [item["id"] for item in plan
                           if item.get("status") == "diff"]
            unconfirmed = sorted(set(pending_ids) - set(args.confirm_row))
            if unconfirmed:
                print(json.dumps({
                    "error": "--apply 拒写：计划内还有未逐行确认的申报记录。",
                    "pending_ids": sorted(pending_ids),
                    "unconfirmed_ids": unconfirmed,
                    "hint": "先不带 --apply 看计划，再对每一条记录 id 用 --confirm-row 确认；"
                            "不接受整表一键确认",
                }, ensure_ascii=False, indent=2), file=sys.stderr)
                return 2
            # 关口过了才备份
            backup = Path(str(db_path)
                          + f".bak.vat_output_tax.{datetime.now():%Y%m%d_%H%M%S}")
            with sqlite3.connect(db_path) as source, sqlite3.connect(backup) as target:
                source.backup(target)
            output["backup"] = str(backup)
            database.set_maintenance_mode(True)
            try:
                output["result"] = apply_backfill(db, plan)
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                database.set_maintenance_mode(False)

        # no_invoices 需人工核对，stale 表示计划生成后又被改动，都不能报成功退出
        needs_review = summary.get("no_invoices", 0) + int(
            (output.get("result") or {}).get("stale", 0))
        output["needs_review"] = needs_review
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        return 2 if needs_review else 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
