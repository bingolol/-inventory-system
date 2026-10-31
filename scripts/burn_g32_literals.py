# -*- coding: utf-8 -*-
"""G-32 存量烧尽 codemod：散写实体类型字符串 → EntityType.X.value。

口径 A（#129）：只处理业务关键子集 11 键。AST 定位（排除文档字符串、f-string
片段、Literal[...] 类型标注、account_type 命名空间），替换 + 导入按需处理：
已有顶层 from operation_result import 且含 EntityType 则不动，缺名则补名，
无导入则按首个使用之前的插入点新增。替换后逐文件 ast.parse + 检测复跑校验。
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
EXCLUDE_PREFIX = ("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/")
TRUTH = BACKEND / "operation_result.py"
EXCLUDED_FILES = {"backend/operation_result.py", "backend/account_codes.py"}

KEY_NAMES = ["PURCHASE_ORDER", "SALE_ORDER", "EXPENSE", "PAYMENT", "RECEIPT",
             "FIXED_ASSET", "FIXED_ASSET_PURCHASE", "PERSONAL_ADVANCE",
             "PERSONAL_ADVANCE_REPAYMENT", "INTANGIBLE_ASSET_PURCHASE", "INVOICE"]

ACCOUNT_TYPE_NAMES = {"account_type", "atype"}


def load_truth():
    tree = ast.parse(TRUTH.read_text(encoding="utf-8"))
    values = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "EntityType":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name) \
                        and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                    values[stmt.targets[0].id] = stmt.value.value
            break
    missing = [name for name in KEY_NAMES if name not in values]
    assert not missing, f"EntityType 缺业务键 {missing}"
    name_by_value = {values[name]: name for name in KEY_NAMES}
    return frozenset(name_by_value), name_by_value


def docstring_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def fstring_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    ids.add(id(sub))
    return ids


def literal_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "Literal":
            for sub in ast.walk(node.slice):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    ids.add(id(sub))
    return ids


def is_account_type_expr(node):
    if isinstance(node, ast.Attribute) and node.attr in ACCOUNT_TYPE_NAMES:
        return True
    return isinstance(node, ast.Name) and node.id in ACCOUNT_TYPE_NAMES


def account_type_context_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left] + list(node.comparators)
            if any(is_account_type_expr(op) for op in operands):
                for part in [node.left] + list(node.comparators):
                    for sub in ast.walk(part):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            ids.add(id(sub))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "startswith" and is_account_type_expr(node.func.value):
            for arg in node.args:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        ids.add(id(sub))
    return ids


def skip_ids(tree):
    return docstring_ids(tree) | fstring_ids(tree) | literal_ids(tree) | account_type_context_ids(tree)


def has_top_level_entity_type_import(tree):
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "operation_result":
            if any(alias.name == "EntityType" for alias in node.names):
                return True
    return False


def insertion_line(tree, first_usage_lineno):
    candidates = [0]
    if tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant):
        candidates.append(tree.body[0].end_lineno)
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node.end_lineno < first_usage_lineno:
            candidates.append(node.end_lineno)
    return max(candidates)


def process(rel_path, keys, name_by_value, apply):
    path = ROOT / rel_path
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    skip = skip_ids(tree)
    data = source.encode("utf-8")
    byte_offs = [0]
    for line in source.splitlines(keepends=True):
        byte_offs.append(byte_offs[-1] + len(line.encode("utf-8")))

    edits = []
    edit_nodes = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in skip and node.value in keys):
            edits.append((byte_offs[node.lineno - 1] + node.col_offset,
                          byte_offs[node.end_lineno - 1] + node.end_col_offset,
                          f"EntityType.{name_by_value[node.value]}.value", node.value))
            edit_nodes.append(node)
    if not edits:
        return None

    edits.sort()
    for (s1, e1, _, _), (s2, e2, _, _) in zip(edits, edits[1:]):
        assert e1 <= s2, f"{rel_path}: 替换区间重叠"
    for start, end, text, _code in sorted(edits, reverse=True):
        data = data[:start] + text.encode("utf-8") + data[end:]

    new_source = data.decode("utf-8")
    tree2 = ast.parse(new_source)
    if not has_top_level_entity_type_import(tree2):
        first_usage = min(node.lineno for node in edit_nodes)
        insert_at = insertion_line(tree2, first_usage)
        lines = new_source.splitlines(keepends=True)
        lines.insert(insert_at, "from operation_result import EntityType\n")
        new_source = "".join(lines)

    tree3 = ast.parse(new_source)  # 语法校验
    remaining = [n for n in ast.walk(tree3)
                 if isinstance(n, ast.Constant) and isinstance(n.value, str)
                 and id(n) not in skip_ids(tree3) and n.value in keys]
    assert not remaining, f"{rel_path}: 替换后仍有 {len(remaining)} 处散写"
    if apply:
        path.write_text(new_source, encoding="utf-8", newline="")
    return len(edits), sorted({code for _, _, _, code in edits})


def main():
    apply = "--apply" in sys.argv
    keys, name_by_value = load_truth()
    total = files = 0
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(EXCLUDE_PREFIX) or rel in EXCLUDED_FILES:
            continue
        result = process(rel, keys, name_by_value, apply)
        if result:
            count, hit_codes = result
            files += 1
            total += count
            print(f"{count:4d}  {rel}  ({','.join(sorted(hit_codes))})")
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"\n[{mode}] 文件 {files}，替换 {total} 处")
    return 0


if __name__ == "__main__":
    sys.exit(main())
