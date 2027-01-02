"""Reject cycles between business command/effect modules, including local imports.

Package initializers and the three command infrastructure modules are composition
boundaries, not business modules. Services have a separate import-linter contract.
"""
from __future__ import annotations

import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

_INFRASTRUCTURE = {"commands.base", "commands.contract", "commands.confirmation"}


def business_dependencies(command_dir: Path) -> dict[str, set[str]]:
    files = {}
    for path in sorted(command_dir.rglob("*.py")):
        if path.name == "__init__.py":
            continue
        module = "commands." + ".".join(path.relative_to(command_dir).with_suffix("").parts)
        if module not in _INFRASTRUCTURE:
            files[module] = path
    graph = {module: set() for module in files}
    for module, path in files.items():
        package = module.rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            names = []
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
                if base:
                    names = [base, *(f"{base}.{item.name}" for item in node.names if item.name != "*")]
            graph[module].update(name for name in names if name in files and name != module)
    return graph


def check_business_dependency_cycles(command_dir: Path) -> tuple[bool, str]:
    try:
        graph = business_dependencies(command_dir)
        if not graph:
            return False, "未找到业务命令模块，边界检查失效"
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        return False, "业务命令/效果契约循环依赖：" + " → ".join(error.args[1])
    except (OSError, SyntaxError, ValueError, ImportError) as error:
        return False, f"业务依赖扫描失败：{error}"
    return True, f"{len(graph)} 个业务模块无循环依赖（含函数内导入）"


# These are composition/schema roots: they deliberately wire implementations or
# expose SQLAlchemy models. They are not business dependency providers.
_COMPOSITION_ROOTS = {
    "commands.base", "commands.contract", "commands.confirmation", "commands.runtime",
    "commands.impact_runtime", "commands.pre_commit_guard", "database", "models", "models_finance",
}


def backend_dependencies(backend_dir: Path) -> dict[str, set[str]]:
    """Resolve both flat and backend-qualified imports, including local imports."""
    files = {}
    for path in sorted(backend_dir.rglob("*.py")):
        relative = path.relative_to(backend_dir)
        if path.name == "__init__.py" or relative.parts[0] in {"scripts", "migrations", "ARCHIVE"}:
            continue
        module = ".".join(relative.with_suffix("").parts)
        if module not in _COMPOSITION_ROOTS:
            files[module] = path
    graph = {module: set() for module in files}
    for module, path in files.items():
        package = ("backend." + module).rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            names = []
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
                if base:
                    names = [base, *(f"{base}.{item.name}" for item in node.names if item.name != "*")]
            normalized = [name.removeprefix("backend.") for name in names]
            graph[module].update(name for name in normalized if name in files and name != module)
    return graph


def check_backend_dependency_cycles(backend_dir: Path) -> tuple[bool, str]:
    try:
        graph = backend_dependencies(backend_dir)
        if not graph:
            return False, "未找到后端业务模块，边界检查失效"
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        return False, "后端业务分层循环依赖：" + " → ".join(error.args[1])
    except (OSError, SyntaxError, ValueError, ImportError) as error:
        return False, f"后端依赖扫描失败：{error}"
    return True, f"{len(graph)} 个后端模块分层无循环（含函数内导入）"
