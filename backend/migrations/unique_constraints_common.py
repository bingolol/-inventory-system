"""唯一性约束迁移注册表与命令行入口（默认 dry-run）。

每个约束一个独立模块，注册到本表；模块必须提供：
  KEY / TITLE / TABLE / check(engine) / apply(engine, dry_run) / rollback(engine, dry_run)

命令行（在 backend 目录执行）：
  python -m migrations.unique_constraints_common --action check
  python -m migrations.unique_constraints_common --action apply                 # dry-run，只打印计划
  python -m migrations.unique_constraints_common --action apply --execute       # 真正执行
  python -m migrations.unique_constraints_common --action rollback --execute    # 回滚

apply/rollback 不带 --execute 时只读，不写库；check 永不写库。
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ConstraintSpec:
    key: str
    title: str
    table: str
    check: Callable[[Any], dict]
    apply: Callable[[Any, bool], dict]
    rollback: Callable[[Any, bool], dict]


_REGISTRY: dict[str, ConstraintSpec] = {}


def register(spec: ConstraintSpec) -> None:
    if spec.key in _REGISTRY:
        raise RuntimeError(f"唯一约束迁移重复注册: {spec.key}")
    _REGISTRY[spec.key] = spec


class ConstraintConflict(RuntimeError):
    """存量数据不满足新约束；迁移必须停下，不自动改写业务数据。"""

    def __init__(self, key: str, details: dict):
        self.key = key
        self.details = details
        super().__init__(
            f"{key} 存在冲突，迁移已停止（未改写任何业务数据）："
            + json.dumps(details, ensure_ascii=False)
        )


def load_registry() -> dict[str, ConstraintSpec]:
    """导入所有约束模块（导入即注册）。"""
    # `python -m migrations.unique_constraints_common` 会让本模块以 __main__ 身份运行；
    # 约束模块再按包路径导入时会拿到第二份模块对象，注册表会看到空表。
    # 这里把包路径指向当前模块，保证注册表只有一份。
    sys.modules["migrations.unique_constraints_common"] = sys.modules[__name__]
    from migrations import (  # noqa: F401
        uq_bank_reference_opening,
        uq_document_sequences,
        uq_expenses_request_id,
        uq_invoice_blue_product,
        uq_invoices_code_no,
        uq_move_supplement_purchase,
        uq_partner_tax_id,
        uq_products_sku,
        uq_recurring_plan_request_id,
    )

    return dict(_REGISTRY)


def _make_engine(db_path: str):
    from sqlalchemy import create_engine

    return create_engine(f"sqlite:///{db_path}")


def _selected(registry: dict[str, ConstraintSpec], keys: list[str] | None):
    if not keys:
        return list(registry.values())
    missing = [key for key in keys if key not in registry]
    if missing:
        raise SystemExit(f"未知约束: {', '.join(missing)}；可选: {', '.join(registry)}")
    return [registry[key] for key in keys]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="唯一性约束迁移（默认 dry-run）")
    parser.add_argument("--action", choices=("check", "apply", "rollback"), default="check")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径；默认当前工作区 inventory.db")
    parser.add_argument("--constraint", action="append", dest="constraints",
                        help="只处理指定约束，可重复；默认全部")
    parser.add_argument("--execute", action="store_true",
                        help="apply/rollback 真正写库；不带此参数时只打印计划")
    args = parser.parse_args(argv)

    from workspace import get_db_path

    db_path = args.db or get_db_path()
    engine = _make_engine(db_path)
    registry = load_registry()
    specs = _selected(registry, args.constraints)
    exit_code = 0

    print(json.dumps({"db": db_path, "action": args.action,
                      "execute": bool(args.execute) if args.action != "check" else False},
                     ensure_ascii=False))
    for spec in specs:
        try:
            if args.action == "check":
                outcome = spec.check(engine)
            elif args.action == "apply":
                outcome = spec.apply(engine, dry_run=not args.execute)
            else:
                outcome = spec.rollback(engine, dry_run=not args.execute)
        except ConstraintConflict as conflict:
            print(json.dumps({"constraint": spec.key, "title": spec.title,
                              "blocked": True, "conflict": conflict.details},
                             ensure_ascii=False, indent=2, default=str))
            exit_code = 1
            continue
        payload = {"constraint": spec.key, "title": spec.title, **outcome}
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        if outcome.get("blocked"):
            exit_code = 1

    engine.dispose()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
