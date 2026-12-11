"""#414 静态判据：报表生产路径不得回退到 legacy 生成器或兜底公式。

扫描 backend 与 mcp_server 生产代码（跳过 ARCHIVE 与 __pycache__）：出现已删除的
ESCAPE_HATCH / OpeningFallback / SubaccountFallback / legacy 生成函数
即判失败。测试与文档不在本判据射程内。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_ROOTS = (ROOT / "backend", ROOT / "mcp_server", ROOT / "scripts")

FORBIDDEN = (
    "ESCAPE_HATCH",
    "OpeningFallback",
    "SubaccountFallback",
    "OPENING_FALLBACK",
    "SUBACCOUNT_FALLBACK",
    "generate_balance_sheet",
    "generate_income_statement",
    "generate_cash_flow_statement",
    "crud.finance.balance_sheet",
    "crud.finance.income_statement",
)


def test_report_production_has_no_legacy_or_fallback():
    hits = []
    for root in PRODUCTION_ROOTS:
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts or "ARCHIVE" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                for token in FORBIDDEN:
                    if token in line:
                        hits.append(f"{path.relative_to(ROOT)}:{lineno} {token}")
    assert not hits, "报表生产路径不得再出现 legacy/回退构造：\n" + "\n".join(hits)
