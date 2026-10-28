"""#36 知识规则 YAML 种子：--check 只读对比，--apply 幂等写入。

用法：
    python scripts/seed_knowledge_rules.py --check
    python scripts/seed_knowledge_rules.py --apply
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'backend'))

from sqlalchemy.exc import OperationalError  # noqa: E402
from database import SessionLocal, init_db, set_maintenance_mode  # noqa: E402
from knowledge.catalog import load_default_catalog  # noqa: E402
from knowledge.coverage import build_coverage  # noqa: E402
from knowledge.resolver import load_records  # noqa: E402
from knowledge.seed import apply_catalog, check_catalog  # noqa: E402
from models_knowledge import KnowledgeRuleGap  # noqa: E402


def _print_coverage(db) -> None:
    """打印当前数据库覆盖摘要。"""
    coverage = build_coverage(load_records(db), db.query(KnowledgeRuleGap).all())
    summary = coverage['summary']
    print(f"覆盖：{summary['total']} 个目标，active {summary['active']}，"
          f"gap {summary['gaps']}，missing {summary['missing']}，"
          f"conflict {summary['conflicts']}")
    for name, group in coverage['reports'].items():
        print(f"  {name}: active {group['active']} / gap {group['gaps']}")
    print(f"  科目: active {coverage['accounts']['active']} / gap {coverage['accounts']['gaps']}")
    print(f"  税种: active {coverage['taxes']['active']} / gap {coverage['taxes']['gaps']}")
    print(f"  业务场景: active {coverage['business_scenes']['active']} / "
          f"gap {coverage['business_scenes']['gaps']}")
    print(f"  交易场景: active {coverage['transaction_scenes']['active']} / "
          f"gap {coverage['transaction_scenes']['gaps']}")


def main() -> int:
    """校验并写入 YAML 规则，返回退出码。"""
    parser = argparse.ArgumentParser(description='#36 知识规则 YAML 种子')
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--check', action='store_true', help='只读对比 YAML 与数据库')
    action.add_argument('--apply', action='store_true', help='幂等写入数据库')
    args = parser.parse_args()

    catalog = load_default_catalog()
    print(f'目录校验通过：{len(catalog.rules)} 条规则，{len(catalog.gaps)} 个缺口')

    if args.check:
        db = SessionLocal()
        try:
            problems = check_catalog(db, catalog)
        except OperationalError as exc:
            if 'no such table' in str(exc).lower():
                print('检查失败：知识规则表结构尚未创建（结构未迁移），请先运行 --apply')
            else:
                print(f'检查失败：数据库查询失败：{exc}')
            return 1
        finally:
            db.close()
        if problems:
            print('检查失败：')
            for problem in problems:
                print(f'  - {problem}')
            return 1
        print('检查通过：数据库与 YAML 一致')
        return 0

    init_db()
    set_maintenance_mode(True)
    db = SessionLocal()
    try:
        counts = apply_catalog(db, catalog)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        set_maintenance_mode(False)
    print(f"写入完成：新增 {counts['inserted']}，更新 {counts['updated']}，"
          f"未变 {counts['unchanged']}；缺口新增 {counts['gaps_inserted']}，"
          f"更新 {counts['gaps_updated']}，未变 {counts['gaps_unchanged']}，"
          f"删除 {counts['gaps_deleted']}")
    db = SessionLocal()
    try:
        _print_coverage(db)
    finally:
        db.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
