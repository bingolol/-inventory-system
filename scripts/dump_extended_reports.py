"""扩展对拍覆盖面：现金流量表 / 增值税 / 申报测算（#259 票面不可宽免项）。

`scripts/check_sign_pool_diff.py` 的 `dump` 只覆盖它自己认得的那批报表；票面点名的
现金流量表、增值税聚合、增值税留抵与本年累计转出、所得税测算不在它的射程内。本脚本补这几面，
产出与 `dump` 同构的 JSON，可直接喂给 `check_sign_pool_diff.py diff`。

用法（与 dump 同接口）：
    python scripts/dump_extended_reports.py --tree <树> --db <库> --out <out.json>

对拍流程（票面口径）：
    1. git archive 出基线树（须已包含 services.report_statements，报表收口后的基线）；
    2. 同一份库，两棵树各跑一次本脚本 + check_sign_pool_diff dump；
    3. diff 两份 JSON；
    4. **先人为造差异证明对拍看得见**，再谈「0 差异」。

两边都 ERROR 时 diff 会报 0 差异——那是假相等。所以 ERROR 键必须单独计数并显示。
"""
import argparse
import json
import os
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path


def _normalize(value):
    """把结果规整成可稳定比对的形态。

    Decimal 带 D: 前缀（`0` 与 `0.00` 必须能区分，否则舍入差异会被抹平）；
    ORM 对象本体一律不进来（内存地址每次不同，是假差异）。
    """
    if isinstance(value, Decimal):
        return f"D:{value}"
    if isinstance(value, float):
        return f"F:{value:.6f}"
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in
                sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, (str, int)) or value is None:
        return value
    # 具名对象按字段归一化，不用 repr：repr 会随类新增字段而变，
    # 那是「对象形状变了」不是「数值变了」，混进对拍里就是假差异
    if hasattr(value, "__dataclass_fields__"):
        # 元数据标记字段不进对拍：它们是「这次是按哪个属期取的」的说明，
        # 不是报表数值；新增这类字段不该让数值对拍报红
        return {name: _normalize(getattr(value, name))
                for name in sorted(value.__dataclass_fields__)
                if name not in _METADATA_FIELDS}
    return f"R:{value!r}"


# 只描述「怎么取的」、不承载报表数值的字段；对拍比的是数值，不跟这类标记
_METADATA_FIELDS = frozenset({"ref_date_assumed"})


def _error(exc):
    return f"ERROR:{type(exc).__name__}:{exc}"


def build_payload(tree: Path, db_path: Path) -> dict:
    os.environ["INVENTORY_WORKSPACE"] = str(db_path.parent)
    sys.path.insert(0, str(tree / "backend"))
    sys.path.insert(0, str(tree))

    from services.report_statements import read_cash_flow_statement
    from crud.finance.tax_declarations import (aggregate_vat_invoices,
                                              compute_carry_forward,
                                              compute_vat_transfer_out_ytd)
    from database import SessionLocal
    from models import Account

    db = SessionLocal()
    # 不写 tree 路径：两棵树路径必然不同，写进去就是一条永远存在的假差异
    payload = {"cases": {}}
    try:
        for account in db.query(Account).order_by(Account.id).all():
            aid = account.id
            case = {}
            try:
                case["cash_flow_statement"] = read_cash_flow_statement(
                    db, aid, "2026-01-01", "2026-07-15")
            except Exception as exc:  # 逐面独立捕获：一面失败不掩盖其他面
                case["cash_flow_statement"] = _error(exc)
            try:
                agg = aggregate_vat_invoices(db, aid,
                                             datetime(2026, 1, 1), datetime(2026, 7, 15))
                case["vat_aggregate"] = {k: v for k, v in agg.items() if k != "account"}
            except Exception as exc:
                case["vat_aggregate"] = _error(exc)
            try:
                case["vat_carry_forward"] = compute_carry_forward(
                    db, account, datetime(2026, 1, 1))
            except Exception as exc:
                case["vat_carry_forward"] = _error(exc)
            try:
                case["vat_transfer_out_ytd"] = compute_vat_transfer_out_ytd(db, aid, 2026, 2)
            except Exception as exc:
                case["vat_transfer_out_ytd"] = _error(exc)
            payload["cases"][f"account-{aid}"] = case
    finally:
        db.close()
    return payload


def count_errors(payload: dict) -> int:
    """ERROR 键个数：两边都 ERROR 时 diff 报 0 差异，是假相等，必须单独看这个数。"""
    total = 0
    for case in payload.get("cases", {}).values():
        for value in case.values():
            if isinstance(value, str) and value.startswith("ERROR:"):
                total += 1
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="扩展报表对拍取数（#259）")
    parser.add_argument("--tree", required=True, help="代码树根目录")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--out", required=True, help="输出 JSON 路径")
    args = parser.parse_args()

    tree = Path(args.tree).resolve()
    db_path = Path(args.db).resolve()
    out = Path(args.out)
    payload = _normalize(build_payload(tree, db_path))
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
                   encoding="utf-8")
    print(json.dumps({"out": str(out), "error_keys": count_errors(payload)},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())