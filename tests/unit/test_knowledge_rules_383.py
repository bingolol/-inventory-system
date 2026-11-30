"""知识规则页面唯一来源防回流护栏（#383）。"""
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PAGE = REPO_ROOT / "frontend" / "src" / "views" / "KnowledgeRules.vue"


def test_page_consumes_shared_sources_without_local_copies():
    source = PAGE.read_text(encoding="utf-8")
    assert "SHORT_STATEMENT_LABELS" in source
    assert "knowledgeTargetTypeOptions" in source
    assert not re.search(
        r"\b(?:const|let|var)\s+(?:TARGET_TYPES|TARGET_TYPE_LABELS|STATEMENT_LABELS)\s*=",
        source,
    )
