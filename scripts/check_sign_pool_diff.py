"""符号池行为不变对拍器：同一份账本，两棵代码树各算一遍报表，逐字段比对。

用法（仓库根或任意目录都可跑；`--tree` 指代码树根，`--db` 指该树要读的 inventory.db）：
    python scripts/check_sign_pool_diff.py snapshot --source backend/inventory.db --dest-workspace <隔离目录>
    python scripts/check_sign_pool_diff.py dump --tree <代码树> --db <隔离目录>/inventory.db --out <json>
    python scripts/check_sign_pool_diff.py diff --a <改造前.json> --b <改造后.json>

改造前的树用 `git archive <基点 SHA> | tar -x -C <临时目录>` 导出，不必再开 worktree。
夹具账本由 `scripts/seed_sign_pool_fixture.py` 建；`snapshot` 以 `mode=ro` 打开源库，
源库全程只读，副本落在隔离工作区。

`dump` 只读账本：报表引擎（DSL 路径）、legacy 直算路径、双路径对账、下钻组成项各算一遍，
把结果规范化成字符串后落 JSON。两棵树的 JSON 逐字段相等即「数值没变」。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path


def _normalize(value):
    """递归把 Decimal/float 落成字符串，避免两棵树因 JSON 数字精度而假差异。"""
    if isinstance(value, Decimal):
        return f"D:{value}"
    if isinstance(value, float):
        return f"F:{value:.6f}"
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    if isinstance(value, (str, int)) or value is None:
        return value
    return f"R:{value!r}"


def _dump(tree: str, db_path: str, out_path: str) -> None:
    tree_root = Path(tree).resolve()
    workspace = Path(db_path).resolve().parent
    os.environ["INVENTORY_WORKSPACE"] = str(workspace)
    # backend 内部互 import 用顶级名，两棵树的 path 必须在导入应用模块之前设好
    sys.path.insert(0, str(tree_root / "backend"))
    sys.path.insert(0, str(tree_root))

    from datetime import datetime

    from crud.finance import generate_balance_sheet, generate_income_statement
    from crud.finance._snapshot import LedgerSnapshot
    from database import SessionLocal
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.definitions.income_statement import INCOME_STATEMENT
    from reports.engine import ReportEngine
    from reports.reconcile import ReportReconciliation, values_for_reconcile
    from utils import end_of_day

    cutoff = datetime(2026, 7, 15)
    period_start = datetime(2026, 1, 1)
    period_end = end_of_day(cutoff)

    db = SessionLocal()
    account_ids = _account_ids(db)
    payload: dict = {"tree": str(tree_root), "cases": {}}
    engine = ReportEngine()
    try:
        for account_id in account_ids:
            key = f"account-{account_id}"
            sn_bs = LedgerSnapshot(db, account_id, bs_cutoff=period_end)
            bs = engine.execute(BALANCE_SHEET, sn_bs, trace=True)
            bs_plain = engine.execute(BALANCE_SHEET, sn_bs)
            recon_bs = ReportReconciliation(db, sn_bs, report_type="balance_sheet").reconcile(
                BALANCE_SHEET, values_for_reconcile(bs_plain, BALANCE_SHEET)).to_dict()

            sn_is = LedgerSnapshot(db, account_id, bs_cutoff=period_end,
                                   period_start=period_start, period_end=period_end)
            is_plain = engine.execute(INCOME_STATEMENT, sn_is)
            is_trace = engine.execute(INCOME_STATEMENT, sn_is, trace=True)
            recon_is = ReportReconciliation(db, sn_is, report_type="income_statement").reconcile(
                INCOME_STATEMENT, values_for_reconcile(is_plain, INCOME_STATEMENT)).to_dict()

            legacy_bs = generate_balance_sheet(db, account_id, "2026-07-15")
            legacy_is = generate_income_statement(db, account_id, "2026-01-01", "2026-07-15")

            payload["cases"][key] = {
                "engine_balance_sheet_trace": bs,
                "engine_balance_sheet": bs_plain,
                "reconcile_balance_sheet": recon_bs,
                "engine_income_statement_trace": is_trace,
                "engine_income_statement": is_plain,
                "reconcile_income_statement": recon_is,
                "legacy_balance_sheet": legacy_bs,
                "legacy_income_statement": legacy_is,
            }
    finally:
        db.close()

    Path(out_path).write_text(json.dumps(_normalize(payload), ensure_ascii=False, indent=1, sort_keys=True),
                              encoding="utf-8")
    print(f"dump 完成：{tree_root} → {out_path}")


def _account_ids(db) -> list[int]:
    from models import Account
    return [row[0] for row in db.query(Account.id).order_by(Account.id).all()]


def _snapshot(source: str, dest_workspace: str) -> None:
    """主库只读快照：以 mode=ro 打开源库，用 backup API 落成独立工作区的 inventory.db。

    源库全程只读；副本落在隔离工作区，报表改造的 A/B 都只读写副本。
    """
    dest_dir = Path(dest_workspace).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    source_uri = f"file:{Path(source).as_posix()}?mode=ro"
    with sqlite3.connect(source_uri, uri=True) as src, \
            sqlite3.connect(dest_dir / "inventory.db") as dst:
        src.backup(dst)
    print(f"快照完成：{source} → {dest_dir / 'inventory.db'}（源库只读）")


def _diff(a_path: str, b_path: str) -> int:
    a = json.loads(Path(a_path).read_text(encoding="utf-8"))
    b = json.loads(Path(b_path).read_text(encoding="utf-8"))
    diffs: list[str] = []
    _walk(a, b, "", diffs)
    if diffs:
        print(f"逐字段差异 {len(diffs)} 处：")
        for line in diffs[:60]:
            print("  ", line)
        return 1
    print("逐字段对拍：0 差异")
    return 0


def _walk(a, b, path, diffs):
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key == "tree":
                continue
            if key not in a or key not in b:
                diffs.append(f"{path}/{key} 只在一侧存在")
                continue
            _walk(a[key], b[key], f"{path}/{key}", diffs)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            diffs.append(f"{path} 长度 {len(a)} != {len(b)}")
            return
        for index, (left, right) in enumerate(zip(a, b)):
            _walk(left, right, f"{path}[{index}]", diffs)
    elif a != b:
        diffs.append(f"{path}: {a!r} != {b!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--source", required=True)
    s.add_argument("--dest-workspace", required=True)
    d = sub.add_parser("dump")
    d.add_argument("--tree", required=True)
    d.add_argument("--db", required=True)
    d.add_argument("--out", required=True)
    f = sub.add_parser("diff")
    f.add_argument("--a", required=True)
    f.add_argument("--b", required=True)
    args = parser.parse_args()
    if args.cmd == "snapshot":
        _snapshot(args.source, args.dest_workspace)
        return 0
    if args.cmd == "dump":
        _dump(args.tree, args.db, args.out)
        return 0
    return _diff(args.a, args.b)


if __name__ == "__main__":
    sys.exit(main())
