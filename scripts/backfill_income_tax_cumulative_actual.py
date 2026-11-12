"""重算历史所得税申报快照的 cumulative_actual_tax_payable_l1（默认只读，--apply 才写）。

不能按「已预缴+特定业务预缴+应补」反推：GT-D11 修复前的应补是本季数，
正数行反推也错。这里按累计利润重算，复用 generate_income_tax_prepayment。
按 AP-29：--apply 必须对计划内每一条 fill/diff 记录用 --confirm-row 逐行确认，
缺一行就 exit 2 拒写；关口在备份之前；写入逐行记 operation_logs。
跑完并验收后删除本脚本（AP-22 一次性迁移）。

用法：
  python scripts/backfill_income_tax_cumulative_actual.py
  python scripts/backfill_income_tax_cumulative_actual.py --account-id 1
  python scripts/backfill_income_tax_cumulative_actual.py --apply --confirm-row 3 --confirm-row 4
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
    parser = argparse.ArgumentParser(
        description="历史所得税申报累计实际应纳重算（按累计利润）")
    parser.add_argument("--account-id", type=int, default=None, help="只处理指定账本")
    parser.add_argument("--apply", action="store_true", help="实际写入（默认只出计划）")
    parser.add_argument("--confirm-row", action="append", default=[], type=int,
                        metavar="ID",
                        help="逐行确认：对计划内每一条 fill/diff 申报记录 id 显式确认，"
                             "可重复；不接受整表一键确认")
    args = parser.parse_args()

    import database
    from migrations.income_tax_cumulative_actual import apply_backfill, plan_backfill

    db_path = Path(database.DB_PATH)
    if args.apply and not db_path.exists():
        print(json.dumps({"mode": "apply", "error": f"数据库文件不存在：{db_path}"},
                         ensure_ascii=False))
        return 1

    # 只有 --apply 才补列结构；dry-run 保持只读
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
            # AP-29 人证关口：累计应纳是金额列，目标值合法只证明「这个值对」，
            # 不证明「这几条申报是人看过要改的」。
            pending_ids = [item["id"] for item in plan
                           if item["status"] in ("fill", "diff")]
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
                          + f".bak.income_tax_cumulative.{datetime.now():%Y%m%d_%H%M%S}")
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

        needs_review = summary.get("needs_review", 0) + int(
            (output.get("result") or {}).get("stale", 0))
        output["needs_review"] = needs_review
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        return 2 if needs_review else 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
