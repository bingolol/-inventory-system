"""只读审计 6711 税收滞纳金历史来源。

用法：
  python scripts/audit_6711_sources.py --db backend/inventory.db
  python scripts/audit_6711_sources.py --db path/to/draft.db --db path/to/other.db

不写数据库；发现 blocker 时退出码为 2。
"""
import argparse
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from migrations.late_fee_6711 import audit_6711, dumps  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="6711 税收滞纳金历史来源只读审计")
    parser.add_argument("--db", action="append", required=True, help="SQLite 数据库路径，可重复")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args()

    results = []
    exit_code = 0
    for db in args.db:
        result = audit_6711(db)
        results.append(result)
        summary = result["summary"]
        print(f"\n== {db} ==")
        print(f"账本 {summary['ledgers']} 个，6711 行 {summary['lines']} 条："
              f"已分类 {summary['classified']}，待确认 {summary['candidate']}，"
              f"阻断 {summary['blocker']}，结转 {summary['closing']}")
        for ledger in result["ledger_results"]:
            print(f"  ledger {ledger['ledger_id']} {ledger['ledger_code']}：{ledger['decision']}")
            for item in ledger["lines"]:
                print(f"    {item['date']} {item['move_name']} {item['source_model']}"
                      f"#{item['source_id']} {item['amount']} → {item['classification']}"
                      f"（{item['reason']}）")
        if not summary["clean"]:
            exit_code = 2
        if args.json:
            print(dumps(result))
    if exit_code:
        print("\n审计发现非滞纳金/来源不清的 6711 行，禁止改名或搬账；请先人工报告并确认。", file=sys.stderr)
    else:
        print("\n审计通过：没有发现非滞纳金业务来源。旧账候选仍需 --confirm-advance-id 人工确认后才能回填。")
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
