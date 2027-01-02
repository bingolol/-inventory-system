"""只读审计历史增值税申报 output_tax_l1 口径；不再物理回填不可变版本。

历史 --apply/--confirm-row 保留明确拒写和无待核时的零写 no-op；票面汇总
不能替代真实申报更正证据。使用正式增值税更正入口处理经核实的当前版本。
"""
import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def main() -> int:
    parser = argparse.ArgumentParser(description="历史增值税申报 output_tax_l1 只读审计")
    parser.add_argument("--account-id", type=int, default=None, help="只审计指定账本")
    parser.add_argument("--apply", action="store_true", help="旧版申请回填；不可变版本须走正式更正，绝不改写")
    parser.add_argument("--confirm-row", action="append", default=[], type=int, metavar="ID",
                        help="逐行核对差异记录 ID；不是新增申报更正版本的授权")
    args = parser.parse_args()

    import database
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from errors import BusinessError
    from migrations.vat_output_tax_backfill import (
        CORRECTION_MESSAGE, CORRECTION_PATH, apply_backfill, plan_backfill,
    )

    mode = "apply" if args.apply else "check"
    db_path = Path(database.DB_PATH).resolve()
    if not db_path.is_file():
        print(json.dumps({"mode": mode, "error": f"数据库文件不存在：{db_path}"}, ensure_ascii=False))
        return 1

    def readonly_connection():
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        con.execute("PRAGMA query_only=ON")
        return con

    # 连旧 --apply 也只打开只读库：不运行 init_db，不补列，不备份，不写审计/金额/凭证。
    engine = create_engine("sqlite://", creator=readonly_connection)
    try:
        with Session(engine) as db:
            plan = plan_backfill(db, args.account_id)
            summary = dict(Counter(item["status"] for item in plan))
            output = {
                "mode": mode,
                "summary": summary,
                "items": plan,
                "write_supported": False,
                "correction_path": CORRECTION_PATH,
                "hint": CORRECTION_MESSAGE,
            }
            if args.apply:
                # 保留旧逐行核对关口；审核这些差异也不能改变历史版本。
                pending_ids = [item["id"] for item in plan if item.get("status") == "diff"]
                unconfirmed = sorted(set(pending_ids) - set(args.confirm_row))
                if unconfirmed:
                    print(json.dumps({
                        **output, "error": "--apply 拒写：计划内还有未逐行确认的申报记录。",
                        "pending_ids": sorted(pending_ids), "unconfirmed_ids": unconfirmed,
                    }, ensure_ascii=False, indent=2, default=str), file=sys.stderr)
                    return 2
                try:
                    output["result"] = apply_backfill(db, plan)
                except BusinessError as failure:
                    print(json.dumps({
                        **output,
                        "error": failure.data["details"],
                        "reason_code": failure.data["reason_code"],
                        "pending_ids": sorted(pending_ids), "unconfirmed_ids": [],
                        "requires_review_ids": failure.data["row_ids"],
                    }, ensure_ascii=False, indent=2, default=str), file=sys.stderr)
                    return 2

            needs_review = summary.get("no_invoices", 0) + summary.get("missing_original", 0)
            output["needs_review"] = needs_review
            print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
            return 2 if needs_review else 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
