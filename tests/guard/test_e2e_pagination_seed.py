"""e2e 分页预置的护栏。

分页用例长期靠 test.skip 兜「数据不足一页」，一跳过就静默零覆盖（2026-10-29 实测 9 条）。
现在改由 frontend/tests/e2e/global-setup.js 调 ensurePaginationRows() 把六类列表补到 11 行，
用例里改成硬断言。本护栏静态盯住这几条前提，不执行被检脚本。

两条播种纪律来自实测与代码核查：
  · 已入账的采购/销售单 DELETE 返回 403 READONLY_DATA（单据锁定、保留审计轨迹），
    所以预置只能建进环境、不做清理；任何"用完删掉"的改写都会让 6 类列表当场不够翻页。
  · reconciliations.spec 有一个 2020-01-01~12-31 的空窗口断言，预置单据日期落进 2020 会把它打挂。
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND = REPO_ROOT / "frontend"
E2E_DIR = FRONTEND / "tests" / "e2e"
SEED = FRONTEND / "tests" / "support" / "pagination-seed.js"
GLOBAL_SETUP = E2E_DIR / "global-setup.js"

# 分页用例曾因这些数据不足而静默跳过；预置失效时必须红，不许回到跳过
FORBIDDEN_SKIPS = ("数据不足一页", "列表为空，跳过")

# test.skip(true, ...) 是用运行期数据条件无条件跳过，绿了也看不出没测到（见测试规范 Test-AP-3）
RUNTIME_CONDITION_SKIP = re.compile(r"test\.skip\(\s*true\s*,")

# 这些名称被别的用例当筛选条件用，预置数据撞上会让那些用例的行集凭空多出来
RESERVED_NAMES = ("助手隔离样例", "E2E往来对账", "虚构隔离供应商")


@pytest.fixture(scope="module")
def seed_source() -> str:
    return SEED.read_text(encoding="utf-8")


def _runnable_specs() -> list[Path]:
    """只看 playwright.config.js 会真正跑的 spec；debug-*/qiaoyou-* 是排除的一次性脚本，不约束。

    testIgnore 可能是三元式（`PLAYWRIGHT_QIAYOU` 开关），取表达式里出现过的全部 glob 并集：
    任一分支排除的 spec 都不约束。
    """
    expression = re.search(
        r"testIgnore:(.*?)(?=\n\s*(?://|[A-Za-z]\w*:))",
        (FRONTEND / "playwright.config.js").read_text(encoding="utf-8"), re.S,
    ).group(1)
    ignore_globs = re.findall(r"'([^']+)'", expression)
    names = [glob.split("/")[-1].lstrip("*") for glob in ignore_globs]
    return [path for path in sorted(E2E_DIR.glob("*.spec.js"), key=lambda p: p.name)
            if not any(fnmatch.fnmatch(path.name, pattern) for pattern in names)]


@pytest.mark.parametrize("spec", _runnable_specs(), ids=lambda p: p.name)
def test_no_spec_skips_on_insufficient_data(spec):
    """分页/编辑类用例不许再用「数据不足」跳过：跳过会让分页路径回到零覆盖。"""
    text = spec.read_text(encoding="utf-8")
    offenders = [phrase for phrase in FORBIDDEN_SKIPS if phrase in text]
    assert offenders == [], f"{spec.name} 用 {offenders} 跳过用例，改为硬断言或补足预置"


@pytest.mark.parametrize("spec", _runnable_specs(), ids=lambda p: p.name)
def test_no_spec_uses_runtime_condition_skip(spec):
    """test.skip(true, ...) 属于运行期条件跳过，统计里算绿但实际零覆盖，改用硬断言。"""
    text = spec.read_text(encoding="utf-8")
    assert not RUNTIME_CONDITION_SKIP.search(text), f"{spec.name} 存在 test.skip(true, ...) 条件跳过"


def test_global_setup_wires_the_seed():
    text = GLOBAL_SETUP.read_text(encoding="utf-8")
    assert "ensurePaginationRows" in text, "global-setup.js 未调用分页预置，六类列表会不够翻页"


def test_min_rows_clears_the_smallest_page_size(seed_source):
    """各列表最小档位是 10 条/页，第 2 页至少要 11 行。"""
    minimum = int(re.search(r"const MIN_ROWS = (\d+)", seed_source).group(1))
    assert minimum >= 11


def test_seed_has_no_hardcoded_2020_date(seed_source):
    assert "2020" not in seed_source, "预置里写死 2020 年会打挂 reconciliations 的空窗口断言"


def test_seed_avoids_names_other_specs_filter_on(seed_source):
    """预置名称一律带「分页」前缀；复用既有用例的筛选名会污染那些用例的行集。"""
    hits = [name for name in RESERVED_NAMES if name in seed_source]
    assert hits == []


def test_seed_covers_the_six_pagination_lists(seed_source):
    """六类列表各补一次；少一类就有一条分页用例回到跳过或失败。"""
    for pathname in ("/api/products", "/api/inventory", "/api/suppliers",
                     "/api/customers", "/api/purchases", "/api/sales"):
        assert pathname in seed_source, f"预置缺少 {pathname}"
