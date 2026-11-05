"""清点：测试模块在**导入期**（模块顶层）执行的写库动作（#257 取证入口）。

判据与 tests/guard 的 G-52 同口径：模块级语句里调用了建会话（SessionLocal/sessionmaker/
get_engine）、建库/建账（init_db/ensure_workspace/建账调用）或 ensure_test_*/create_account_*
形态，或把会话工厂按名字绑进模块作用域。本脚本给的是「逐文件逐行」清单，G-52 是同一形状
在护栏里的自动拦截；两者口径漂移时以 G-52 为准并回改本脚本。

用法：python scripts/scan_import_time_writes.py [相对仓根的目录，默认 tests test_support]
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SESSION_CALLS = frozenset({"SessionLocal", "sessionmaker", "get_engine"})
WRITE_CALLS = frozenset({
    "init_db", "ensure_workspace", "_ensure_account_identity", "ensure_account_identity",
    "ensure_default_account", "create_account",
})
WRITE_PREFIXES = ("ensure_test_", "create_account_")
TOOLING_CALLS = frozenset({"create_engine", "sessionmaker", "create_all"})
TEMP_ENGINE_MARK = ("sqlite:///:memory:", "tempfile", "gettempdir", "_temp", "test_engine",
                    "tmp_path")
SESSION_FACTORY_IMPORT = "SessionLocal"


def top_level_calls(node: ast.stmt):
    """只取真正在导入期求值的调用：函数/类定义的 body 不执行，但装饰器与参数默认值会求值。"""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        extras = list(node.decorator_list) + list(node.args.defaults) \
            + [d for d in node.args.kw_defaults if d]
    elif isinstance(node, ast.ClassDef):
        extras = list(node.decorator_list) + list(node.bases) + [kw.value for kw in node.keywords]
    else:
        extras = None
    if extras is None:
        yield from (n for n in ast.walk(node) if isinstance(n, ast.Call))
        return
    for extra in extras:
        if extra is None:
            continue
        yield from (n for n in ast.walk(extra) if isinstance(n, ast.Call))


def _call_name(call: ast.Call) -> str:
    return getattr(call.func, "id", None) or getattr(call.func, "attr", None) or ""


def _is_tooling(call: ast.Call) -> bool:
    """独立临时 engine 工装：实参里带临时库标识，建的是本进程私有库。"""
    rendered = ast.unparse(call)
    return any(mark in rendered for mark in TEMP_ENGINE_MARK)


def _bound_session_factory(tree: ast.Module) -> set[str]:
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "database":
            for alias in node.names:
                if alias.name == SESSION_FACTORY_IMPORT:
                    bound.add(alias.asname or alias.name)
    return bound


def _module_scope_names(tree: ast.Module, names: set[str]) -> set[str]:
    used: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id in names:
                used.add(sub.id)
    return used


def scan_source(source: str) -> tuple[list[tuple[int, str]], list[str]]:
    """返回 (导入期写库命中 [(行, 符号)], 绑进模块的会话工厂别名)。"""
    tree = ast.parse(source)
    hits: list[tuple[int, str]] = []
    for node in tree.body:
        for call in top_level_calls(node):
            name = _call_name(call)
            if not name:
                continue
            if name in TOOLING_CALLS and _is_tooling(call):
                continue
            if name in SESSION_CALLS or name in WRITE_CALLS or name.startswith(WRITE_PREFIXES):
                hits.append((getattr(node, "lineno", call.lineno), name))
    return sorted(set(hits)), sorted(_module_scope_names(tree, _bound_session_factory(tree)))


def main(argv: list[str]) -> int:
    roots = argv or ["tests", "test_support"]
    files = 0
    rows: list[str] = []
    unparsed: list[str] = []
    scanned: list[Path] = []
    for root in roots:
        base = REPO_ROOT / root
        if not base.is_dir():
            print(f"[{root}] 目录不存在：{base}")
            return 1
        scanned.extend(sorted(base.rglob("*.py")))
    for path in sorted(scanned):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        try:
            hits, bound = scan_source(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            unparsed.append(rel)
            continue
        if hits or bound:
            files += 1
        for line, name in hits:
            rows.append(f"{rel}:{line}  {name}()")
        for alias in bound:
            rows.append(f"{rel}:1  绑定会话工厂 {alias}（模块作用域）")
    print(f"[{'/'.join(roots)}] 模块顶层有写库动作的文件 {files} 个，命中 {len(rows)} 处；"
          f"扫描器无法解析 {len(unparsed)} 个文件（不计入覆盖）")
    for row in rows:
        print("  " + row)
    for rel in unparsed:
        print("  [未解析] " + rel)
    return 0 if not unparsed else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))