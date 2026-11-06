"""受影响选靶：静态 import 闭包，算「改动文件 → 应跑的测试文件」。

第一性原则：只跑受改动影响的测试。日常迭代用（脚本层 affected），收口仍跑
quick、合并仍跑 full——静态映射的盲区（动态 importlib、monkeypatch 间接依赖、
HTTP 层经 app fixture 的隐式依赖）由分层兜底，不在本模块射程内。

映射规则：
- backend/** 与 mcp_server/** 的裸 import（`from cost_engine import x`、
  `from domain.line_tax import y`、`from routers import export`）解析为仓库内
  模块路径；`from routers import export` 这类「from 包 import 具体模块」必须
  展开别名，否则 routers 层全部漏映射（原型实测踩过）。
- tests/**/*.py 的 backend 依赖记入 test_deps；测试之间的依赖（tests/helpers、
  tests/factories）记入 test_to_test——改共享工装要命中所有 import 它的测试。
- conftest 的依赖是所有测试共享（pytest 自动加载），改 conftest 直接判地基。

地基判定：命中测试文件占比 > GROUND_HIT_RATIO，或改动即 conftest。地基改动的
影响面等价全量，选靶没有意义，调用方应转跑 quick。
"""

from __future__ import annotations

import ast
import os
from collections import deque
from dataclasses import dataclass, field

CODE_ROOTS = ("backend", "mcp_server")
TEST_EXCLUDED_PREFIXES = ("tests/fixtures/",)
GROUND_HIT_RATIO = 0.5


def _to_rel_posix(path) -> str:
    return str(path).replace("\\", "/")


def _is_test_file(rel: str) -> bool:
    return rel.startswith("tests/") and rel.endswith(".py") and \
        not rel.startswith(TEST_EXCLUDED_PREFIXES)


def _is_collectable(rel: str) -> bool:
    """pytest 默认收集口径（python_files = test_*.py）；helpers/conftest 不算。"""
    return _is_test_file(rel) and os.path.basename(rel).startswith("test_")


def resolve_module(name: str, on_disk) -> str | None:
    """import 目标名 → 仓库相对模块路径；找不到返回 None（外部依赖）。

    两种形态都要认：裸名（`from cost_engine import x`，sys.path 含 backend）
    与带根前缀（`from backend.cost_engine import x`）。完整名优先于包 __init__。
    """
    parts = name.split(".")
    if parts[0] in CODE_ROOTS:
        candidates = ["/".join(parts) + ".py",
                      "/".join(parts[:-1] + ["__init__.py"])]
    else:
        candidates = []
        for root in CODE_ROOTS:
            candidates.append("/".join((root, *parts)) + ".py")
            candidates.append("/".join((root, *parts, "__init__.py")))
    for candidate in candidates:
        if on_disk(candidate):
            return candidate
    return None


def imports_of(root, rel: str) -> list[str]:
    """文件全部 import 目标名（含函数内延迟 import 与 from-import 别名展开）。"""
    try:
        source = open(os.path.join(root, rel), encoding="utf-8").read()
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return []
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
            for alias in node.names:
                if alias.name != "*":
                    names.append(f"{node.module}.{alias.name}")
    return names


@dataclass
class DependencyGraph:
    module_deps: dict[str, set[str]] = field(default_factory=dict)
    test_deps: dict[str, set[str]] = field(default_factory=dict)
    test_to_test: dict[str, set[str]] = field(default_factory=dict)
    shared: set[str] = field(default_factory=set)

    @property
    def test_count(self) -> int:
        return len(self.test_deps)


def build_graph(root) -> DependencyGraph:
    """扫仓库建依赖图：生产模块互依赖 + 测试依赖 + 测试间依赖 + conftest 共享。"""
    root_str = _to_rel_posix(root)
    on_disk = lambda rel: os.path.isfile(os.path.join(root_str, rel))

    graph = DependencyGraph()
    code_files = []
    for base in CODE_ROOTS:
        base_dir = os.path.join(root_str, base)
        for dirpath, _dirnames, filenames in os.walk(base_dir):
            rel_dir = _to_rel_posix(os.path.relpath(dirpath, root_str))
            for filename in filenames:
                if filename.endswith(".py"):
                    code_files.append("/".join((rel_dir, filename)))

    for rel in code_files:
        deps: set[str] = set()
        for name in imports_of(root_str, rel):
            target = resolve_module(name, on_disk)
            if target and target != rel:
                deps.add(target)
        graph.module_deps[rel] = deps

    tests_root = os.path.join(root_str, "tests")
    if os.path.isdir(tests_root):
        for dirpath, _dirnames, filenames in os.walk(tests_root):
            rel_dir = _to_rel_posix(os.path.relpath(dirpath, root_str))
            for filename in filenames:
                if not filename.endswith(".py"):
                    continue
                rel = "/".join((rel_dir, filename))
                if not _is_test_file(rel):
                    continue
                for name in imports_of(root_str, rel):
                    target = resolve_module(name, on_disk)
                    if target and target != rel:
                        graph.test_deps.setdefault(rel, set()).add(target)
                    elif target is None and name.startswith("tests.") and \
                            on_disk(name.replace(".", "/") + ".py"):
                        internal = name.replace(".", "/") + ".py"
                        if internal != rel:
                            graph.test_to_test.setdefault(rel, set()).add(internal)

    # conftest 的依赖对所有测试生效（pytest 自动加载，作用域 >= 所在目录）
    for deps_map in (graph.test_deps, graph.test_to_test):
        for rel, deps in list(deps_map.items()):
            if rel.endswith("conftest.py"):
                graph.shared |= deps
    return graph


@dataclass
class Impact:
    changed: list[str]
    affected_modules: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    is_ground: bool = False
    ground_reason: str = ""


def compute_impact(graph: DependencyGraph, changed: list[str]) -> Impact:
    """改动列表 → 受影响模块闭包 + 应跑测试集；地基改动判 is_ground 并给原因。"""
    changed = [_to_rel_posix(c) for c in changed]
    result = Impact(changed=changed)

    conftest_changed = [c for c in changed if _is_test_file(c) and c.endswith("conftest.py")]
    if conftest_changed:
        result.is_ground = True
        result.ground_reason = f"改动含 conftest（{', '.join(conftest_changed)}），依赖被所有测试共享"
        return result

    code_changed = [c for c in changed if c in graph.module_deps]

    # 反向闭包：谁（直接或间接）import 了改动模块
    affected: set[str] = set(code_changed)
    queue = deque(code_changed)
    while queue:
        current = queue.popleft()
        for module, deps in graph.module_deps.items():
            if module not in affected and current in deps:
                affected.add(module)
                queue.append(module)
    result.affected_modules = sorted(affected)

    hits: set[str] = set()
    for test, deps in graph.test_deps.items():
        if deps & affected:
            hits.add(test)
    # tests 内共享工装（helpers/factories/support）：改它命中所有 import 它的测试
    for test, internal in graph.test_to_test.items():
        if internal & set(changed):
            hits.add(test)
    # 改动本身是可收集的测试文件：直接跑它（helpers/conftest 不算）
    hits.update(c for c in changed if _is_collectable(c))

    result.test_files = sorted(hits)
    # conftest 共享依赖（database/main/models 等，pytest 自动加载）：改动模块本身就是
    # 共享地基时全量。注意不参与闭包放大——业务模块经依赖链几乎都能到 main，若
    # 「闭包撞上 shared」也判全量，affected 层对业务模块整体失效；间接的 HTTP 行为
    # 变化由收口 quick 兜底（这是静态选靶的既定口径，见测试规范「受影响选靶」）。
    if set(code_changed) & graph.shared:
        result.is_ground = True
        result.ground_reason = (
            "改动模块是 conftest 共享依赖（pytest 自动加载，所有测试都经它）——转跑 quick。"
        )
        return result
    if graph.test_count and len(result.test_files) / graph.test_count > GROUND_HIT_RATIO:
        result.is_ground = True
        result.ground_reason = (
            f"命中 {len(result.test_files)}/{graph.test_count} 个测试文件"
            f"（{len(result.test_files) * 100 // graph.test_count}% > {int(GROUND_HIT_RATIO * 100)}%），"
            "改的是地基模块，选靶等价全量"
        )
    return result
