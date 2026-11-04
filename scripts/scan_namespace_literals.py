#!/usr/bin/env python3
"""同值字面量的命名空间取证：列出「值恰好等于某个 EntityType 成员」的字符串，按 AST 位置分类。

**G-32 违规清单 ≠ 同值字面量全集**，所以取全集要用这里，不能拿护栏输出当清单手数。
护栏 `rules.py` 的 `_g32_context_exempt` 天然放过三类位置：字典键、下标切片、
作为字典键的元组元素（#202 就是漏在这里——`changes["tax_payable"]` 是下标键位，
护栏不拦，我当时据此判定「只有 6 处消费点」）。元组/列表元素与比较、聚合调用仍按实体键拦。

更要紧的是：同值不等于同命名空间。报表行字段键、响应/回执展示键、预缴申报结果键、
费用类别都能与实体成员同名，是否改引命名真相源要按「有没有按名消费方」逐个判，
不能按值一把烧。

用法：
    python scripts/scan_namespace_literals.py            # 全仓，按值分组
    python scripts/scan_namespace_literals.py --json      # 机器可读
    python scripts/scan_namespace_literals.py tax_payable # 只看某个值
"""
import argparse
import ast
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRUTH_SOURCE = "backend/operation_result.py"
SCAN_DIRS = ("backend", "mcp_server", "scripts")
# 测试与护栏副本不算生产消费点
SKIP_PARTS = ("tests", "__pycache__", "frontend")


def entity_values() -> dict[str, str]:
    """从真相源 AST 取 EntityType 成员值 → 成员名。"""
    tree = ast.parse((ROOT / TRUTH_SOURCE).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "EntityType":
            out = {}
            for stmt in node.body:
                if (isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)):
                    out[stmt.value.value] = stmt.targets[0].id
            return out
    raise SystemExit(f'{TRUTH_SOURCE} 未解析到 EntityType 成员，真相源被破坏')


def position_of(node: ast.AST, parent: dict) -> tuple[str, str]:
    """返回（位置类别，实体字段名或宿主线索）。"""
    holder = parent.get(node)
    if holder is None:
        return ('other', '')
    if isinstance(holder, ast.Dict) and node in holder.keys:
        return ('dict_key', '')
    if isinstance(holder, ast.Subscript) and holder.slice is node:
        return ('subscript_key', getattr(holder.value, 'id', '')
                or ast.unparse(holder.value)[:40])
    if isinstance(holder, ast.Tuple):
        gp = parent.get(holder)
        if isinstance(gp, ast.Dict) and holder in gp.keys:
            return ('tuple_in_dict_key', '')
        return ('tuple_element', '')
    if isinstance(holder, ast.List):
        return ('list_element', '')
    if isinstance(holder, ast.Set):
        return ('set_element', '')
    if isinstance(holder, ast.keyword):
        return ('keyword_arg', holder.arg or '')
    if isinstance(holder, ast.Assign):
        targets = [ast.unparse(t) for t in holder.targets]
        return ('assign_value', '/'.join(targets))
    if isinstance(holder, ast.Compare):
        return ('compare_operand', ast.unparse(holder)[:60])
    if isinstance(holder, ast.Call):
        return ('call_positional', ast.unparse(holder.func)[:40])
    return ('other', type(holder).__name__)


def scan(only_value: str | None = None) -> list[dict]:
    values = entity_values()
    hits = []
    for base in SCAN_DIRS:
        for path in sorted((ROOT / base).rglob('*.py')):
            rel = path.relative_to(ROOT).as_posix()
            if rel == TRUTH_SOURCE or any(part in SKIP_PARTS for part in rel.split('/')):
                continue
            try:
                tree = ast.parse(path.read_text(encoding='utf-8'))
            except SyntaxError:
                continue
            parent = {}
            for node in ast.walk(tree):
                for child in ast.iter_child_nodes(node):
                    parent[child] = node
            for node in ast.walk(tree):
                if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                    continue
                if node.value not in values:
                    continue
                if only_value and node.value != only_value:
                    continue
                kind, hint = position_of(node, parent)
                hits.append({
                    'value': node.value, 'member': values[node.value],
                    'position': kind, 'hint': hint, 'file': rel, 'line': node.lineno,
                })
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('value', nargs='?', help='只看这个取值（EntityType 成员值）')
    parser.add_argument('--json', action='store_true', help='输出机器可读 JSON')
    args = parser.parse_args()

    hits = scan(args.value)
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=1))
        return 0

    grouped: dict[str, list[dict]] = defaultdict(list)
    for hit in hits:
        grouped[hit['value']].append(hit)
    print(f'同值字面量 {len(hits)} 处，覆盖 {len(grouped)} 个 EntityType 取值：')
    for value in sorted(grouped):
        items = grouped[value]
        keyed = sum(1 for item in items if item['position'] in
                    ('dict_key', 'subscript_key', 'tuple_in_dict_key'))
        print(f'\n{value}（EntityType.{items[0]["member"]}）共 {len(items)} 处，'
              f'其中 G-32 豁免的键位/下标位 {keyed} 处：')
        for item in sorted(items, key=lambda h: (h['file'], h['line'])):
            where = f' [{item["hint"]}]' if item['position'] in (
                'subscript_key', 'call_positional', 'keyword_arg', 'assign_value') else ''
            print(f'  {item["file"]}:{item["line"]}  {item["position"]}{where}')
    return 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.exit(main())
