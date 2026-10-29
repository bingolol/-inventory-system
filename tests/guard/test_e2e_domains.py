"""e2e 业务域表的完整性护栏。

域表在 scripts/run_isolated_browser_tests.py；不带参数跑「全量」时只跑域表里列出的
spec，所以 spec 落不进任何域就会静默失联（2026-10-29 实测 financial-reports、navigation、
business-todos、report-evidence、report-versions 五个 spec 共 19 条用例从未被执行）。
本护栏用静态解析比对域表与真实 spec 清单，不执行被检脚本。
"""
from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER = REPO_ROOT / "scripts" / "run_isolated_browser_tests.py"
PLAYWRIGHT_CONFIG = REPO_ROOT / "frontend" / "playwright.config.js"
E2E_DIR = REPO_ROOT / "frontend" / "tests" / "e2e"


def _module_constant(name: str):
    tree = ast.parse(RUNNER.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{RUNNER.name} 里找不到常量 {name}")


def _domain_filters() -> dict[str, list[str]]:
    return dict(_module_constant("E2E_MODULES"))


def _ignore_globs() -> list[str]:
    """playwright.config.js 里 testIgnore 的 glob。

    它可能是三元式（`PLAYWRIGHT_QIAYOU` 开关决定 qiaoyou 类是否排除），所以取表达式里
    出现过的全部 glob 的并集：任一分支排除的 spec 都不算「域表必须覆盖」的可运行 spec。
    """
    expression = re.search(
        r"testIgnore:(.*?)(?=\n\s*(?://|[A-Za-z]\w*:))",
        PLAYWRIGHT_CONFIG.read_text(encoding="utf-8"), re.S,
    ).group(1)
    return re.findall(r"'([^']+)'", expression)


@pytest.fixture(scope="module")
def runnable_specs() -> list[str]:
    """真实可运行的 spec 文件名，已按 playwright.config.js 的 testIgnore 排除。"""
    specs = []
    for path in sorted(E2E_DIR.glob("*.spec.js")):
        if any(fnmatch.fnmatch(path.name, glob.split("/")[-1]) for glob in _ignore_globs()):
            continue
        specs.append(path.name)
    return specs


def test_every_runnable_spec_belongs_to_a_domain(runnable_specs):
    filters = _domain_filters()
    covered = {
        spec
        for globs in filters.values()
        for glob in globs
        # 'intake' 这类宽匹配按前缀命中多个 spec，与 playwright 的路径正则语义一致
        for spec in runnable_specs
        if glob in spec or spec.startswith(glob)
    }
    assert sorted(set(runnable_specs) - covered) == []


def test_no_spec_is_assigned_to_two_domains(runnable_specs):
    filters = _domain_filters()
    hits: dict[str, list[str]] = {}
    for domain, globs in filters.items():
        for glob in globs:
            for spec in runnable_specs:
                if glob in spec or spec.startswith(glob):
                    hits.setdefault(spec, []).append(domain)
    duplicated = {spec: domains for spec, domains in hits.items() if len(set(domains)) > 1}
    assert duplicated == {}


def test_every_domain_has_an_ascii_alias():
    aliases = _module_constant("DOMAIN_ALIASES")
    domains = list(_domain_filters())
    assert sorted(aliases.values()) == sorted(domains)
    assert len(aliases) == len(domains)


def test_filter_words_carry_spec_suffix():
    """裸词会撞仓库根目录名 inventory-system，让单域运行退化成跑全量（见测试规范）。"""
    wide_match_only = {"intake"}
    offenders = [
        glob
        for globs in _domain_filters().values()
        for glob in globs
        if ".spec" not in glob and glob not in wide_match_only
    ]
    assert offenders == []
