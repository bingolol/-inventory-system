# -*- coding: utf-8 -*-
"""G-31 存量烧尽 codemod：散写科目字面量 → account_codes 命名常量。

AST 定位（排除文档字符串与 f-string 片段），同值替换 + 按需插入导入；
只处理值 ∈ CHART_OF_ACCOUNTS 的字符串常量，替换后逐文件重新 ast.parse 校验。
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
EXCLUDE_PREFIX = ("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/")
TRUTH = BACKEND / "account_codes.py"


def load_truth():
    tree = ast.parse(TRUTH.read_text(encoding="utf-8"))
    codes = None
    name_by_code = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "CHART_OF_ACCOUNTS" for t in node.targets):
            codes = frozenset(elt.elts[0].value for elt in node.value.elts)
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                name_by_code[value.value] = name
    assert codes and name_by_code, "真相源解析失败"
    assert set(name_by_code) == codes, "命名常量与账套清单不一致"
    return codes, name_by_code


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


def insertion_line(tree, first_usage_lineno):
    """导入插入点：首个使用之前、且尽量靠后的顶层 import 之后。

    仓库存在故意的文件中部导入（models_finance 的 noqa: E402 防循环模式），
    一律插到"最后一个顶层 import"会把导入放到使用之后（models.py:779 实测踩坑）。
    """
    candidates = [0]
    if tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant):
        candidates.append(tree.body[0].end_lineno)  # 模块 docstring 之后
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node.end_lineno < first_usage_lineno:
            candidates.append(node.end_lineno)  # 0-based 行号（end_lineno 为 1-based）
    return max(candidates)


def process(rel_path, codes, name_by_code, apply):
    path = ROOT / rel_path
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    skip = docstring_ids(tree) | fstring_ids(tree)
    # ast 的 col_offset 是 UTF-8 字节偏移：含中文的行必须全程按字节操作
    data = source.encode("utf-8")
    line_bytes = source.splitlines(keepends=True)
    byte_offs = [0]
    for line in line_bytes:
        byte_offs.append(byte_offs[-1] + len(line.encode("utf-8")))

    def abs_off(lineno, col):
        return byte_offs[lineno - 1] + col

    edits = []
    edit_nodes = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in skip and node.value in codes):
            edits.append((abs_off(node.lineno, node.col_offset),
                          abs_off(node.end_lineno, node.end_col_offset),
                          name_by_code[node.value], node.value))
            edit_nodes.append(node)
    if not edits:
        return None

    edits.sort()
    for (s1, e1, _, _), (s2, e2, _, _) in zip(edits, edits[1:]):
        assert e1 <= s2, f"{rel_path}: 替换区间重叠 {s1}-{e1} vs {s2}-{e2}"

    for start, end, name, _code in sorted(edits, reverse=True):
        data = data[:start] + name.encode("utf-8") + data[end:]

    names = sorted({name for _, _, name, _ in edits})
    import_line = f"from account_codes import {', '.join(names)}\n"
    first_usage = min(node.lineno for node in edits_nodes)
    tree2 = ast.parse(data.decode("utf-8"))
    insert_at = insertion_line(tree2, first_usage)
    new_source = data.decode("utf-8")
    lines = new_source.splitlines(keepends=True)
    lines.insert(insert_at, import_line)
    new_source = "".join(lines)

    tree3 = ast.parse(new_source)  # 语法校验
    remaining = [
        node for node in ast.walk(tree3)
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in (docstring_ids(tree3) | fstring_ids(tree3))
            and node.value in codes)
    ]
    assert not remaining, f"{rel_path}: 替换后仍有 {len(remaining)} 处散写"
    if apply:
        path.write_text(new_source, encoding="utf-8", newline="")
    return len(edits), sorted({code for _, _, _, code in edits})


def main():
    apply = "--apply" in sys.argv
    codes, name_by_code = load_truth()
    total = 0
    files = 0
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(EXCLUDE_PREFIX) or rel == "backend/account_codes.py":
            continue
        result = process(rel, codes, name_by_code, apply)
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
