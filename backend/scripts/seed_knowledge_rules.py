"""幂等写入知识规则种子。

用法：
    python backend/scripts/seed_knowledge_rules.py
    python backend/scripts/seed_knowledge_rules.py --dry-run

知识规则是参考数据，不是账本业务数据；本脚本是 #36 明确要求的种子入口，
不走业务 API（AP-15 的适用对象是业务数据），只写 knowledge_rules 表，
不碰账本、凭证和申报数据。首次在空白工作区运行会调用应用标准 init_db()
建表/迁移，但不写入业务数据。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import SessionLocal, init_db, set_maintenance_mode  # noqa: E402
from knowledge.catalog import RULE_CATALOG  # noqa: E402
from knowledge.coverage import validate_coverage  # noqa: E402
from knowledge.seed import seed_rules  # noqa: E402
from knowledge.spec import CatalogError, validate_catalog  # noqa: E402
from models_knowledge import KnowledgeRule  # noqa: E402


def _print_coverage(coverage) -> None:
    """打印覆盖矩阵摘要。"""
    summary = coverage['summary']
    print(f"覆盖矩阵：{summary['total']} 个 scope，active {summary['active']}，"
          f"gap {summary['gaps']}，missing {summary['missing']}，"
          f"conflict {summary['conflicts']}")
    for name, group in coverage['reports'].items():
        print(f"  {name}: active {group['active']} / gap {group['gaps']} / "
              f"missing {group['missing']}")
    print(f"  在用科目: active {coverage['accounts']['active']} / "
          f"gap {coverage['accounts']['gaps']} / missing {coverage['accounts']['missing']}")
    print(f"  税种: active {coverage['taxes']['active']} / gap {coverage['taxes']['gaps']} / "
          f"missing {coverage['taxes']['missing']}")


def main() -> int:
    """校验并幂等写入规则，返回退出码。"""
    parser = argparse.ArgumentParser(description='幂等写入知识规则种子')
    parser.add_argument('--dry-run', action='store_true', help='只校验目录，不写数据库')
    args = parser.parse_args()

    specs = validate_catalog(RULE_CATALOG)
    coverage, problems = validate_coverage(specs)
    if problems:
        print('目录校验失败：')
        for problem in problems:
            print(f'  - {problem}')
        return 1
    print(f'目录校验通过：{len(specs)} 条规则')
    _print_coverage(coverage)
    if args.dry_run:
        print('dry-run：未写数据库')
        return 0

    init_db()
    set_maintenance_mode(True)
    db = SessionLocal()
    try:
        result = seed_rules(db, specs)
        db.commit()
    except CatalogError as exc:
        db.rollback()
        print(f'写入失败：{exc}')
        return 1
    finally:
        db.close()
        set_maintenance_mode(False)

    print(f"写入完成：新增 {result['inserted']}，更新 {result['updated']}，"
          f"未变 {result['unchanged']}，降级 {result['deprecated']}，"
          f"目录共 {result['total']} 条")

    set_maintenance_mode(True)
    db = SessionLocal()
    try:
        rows = db.query(KnowledgeRule).all()
        coverage, problems = validate_coverage(rows)
    finally:
        db.close()
        set_maintenance_mode(False)
    if problems:
        print('写入后覆盖校验失败：')
        for problem in problems:
            print(f'  - {problem}')
        return 1
    _print_coverage(coverage)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
