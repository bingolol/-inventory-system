"""业务值默认值的取数入口审计（#244，默认只打印、零写操作）。

用法：
  python scripts/audit_business_value_defaults.py            # 打印三档计数与清单
  python scripts/audit_business_value_defaults.py --stats    # 只打印计数
  python scripts/audit_business_value_defaults.py --list     # 打印全部调用点
  python scripts/audit_business_value_defaults.py --scope <目录或文件>   # 正对照：只扫指定路径

判据不手抄：键集、词表、默认值判定、写入链路作用域全部从 tests/guard/rules.py 取
（_g40_business_keys / _g40_business_vocab / _g40_business_default /
_g40_in_write_path / _g40_sanction_pairs）。脚本只做枚举与计数，不改任何文件，
也不放宽任何判据——它报的是「判据已经会报、但被豁免表或键集口径挡住」的位置。

三档计数（口径沿用 #208）：
  1. 豁免条目数            _G40_DEFAULT_SANCTIONS 的条目数（判据豁免登记）；
  2. 命中调用点数          (.get 字符串键 ∪ 默认参数 ∪ 关键字实参) 落在豁免 (文件,键) 上的调用点；
  3. 其中默认值为业务值的调用点数  第 2 档里默认值确为业务值（词表内字面量/模块常量）的调用点。

另有「键集口径差异」一节：关键字实参/默认参数两档今天用 _g40_model_truth_roots（111 个
_lN 词根），统一到 _g40_business_keys（392 键）后会多出的命中。本票不统一（属业务修复，
见 _G40_KEY_SET_GAP），但要求这个差异可枚举、可计数。

退出码：0 = 正常；2 = 参数非法。
"""
from __future__ import annotations

import argparse
import ast
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.guard import rules  # noqa: E402


def _iter_files(scope: Path):
    """按 python_no_fallback 范围枚举文件；scope 给出时只扫 scope 下的文件（正对照用）。"""
    scope_rel = None
    if scope is not None:
        try:
            scope_rel = scope.resolve().relative_to(REPO_ROOT).as_posix()
        except ValueError:
            scope_rel = None
    for rel, source in rules.iter_scope_files(REPO_ROOT, rules.SCOPES["python_no_fallback"]):
        if scope_rel is not None and not rel.startswith(scope_rel):
            continue
        yield rel, source


def _callee(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def sites_from_source(rel: str, source: str) -> list[dict]:
    """单个文件源码里的「形状 × 业务键」调用点（正对照与用例直接传源码，不落盘）。"""
    business_keys = rules._g40_business_keys()
    vocab = rules._g40_business_vocab()
    sanctioned = rules._g40_sanction_pairs()
    sites: list[dict] = []

    for rel, source in ((rel, source),):
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        local_names = rules._g40_local_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "get" and len(node.args) == 2 \
                    and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                key = node.args[0].value
                if not (key in business_keys or key.endswith(rules._G40_ACCOUNT_KEY_SUFFIX)):
                    continue
                guessed = rules._g40_business_default(node.args[1], local_names)
                sites.append({
                    "path": rel, "line": node.lineno, "key": key, "shape": "dict_default",
                    "default": ast.unparse(node.args[1]), "business_default": guessed,
                    "sanctioned": (rel, key) in sanctioned,
                    "in_write_path": rules._g40_in_write_path(rel),
                    "callee": _callee(node),
                })
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                params = list(zip(reversed(node.args.args), reversed(node.args.defaults)))
                params += list(zip(node.args.kwonlyargs, node.args.kw_defaults))
                for arg, default in params:
                    # 与 _detect_g40 的默认参数档同口径：词表内的字符串字面量才算猜值
                    if default is None or arg.arg not in business_keys:
                        continue
                    if not (isinstance(default, ast.Constant) and isinstance(default.value, str)
                            and default.value in vocab):
                        continue
                    guessed = rules._g40_business_default(default, local_names)
                    if guessed is None:
                        continue
                    sites.append({
                        "path": rel, "line": node.lineno, "key": arg.arg,
                        "shape": "default_parameter", "default": ast.unparse(default),
                        "business_default": guessed,
                        "sanctioned": (rel, arg.arg) in sanctioned,
                        "in_write_path": rules._g40_in_write_path(rel),
                        "callee": f"def {node.name}",
                    })
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if not kw.arg or kw.arg not in business_keys:
                        continue
                    if not (isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
                            and kw.value.value in vocab):
                        continue
                    sites.append({
                        "path": rel, "line": node.lineno, "key": kw.arg,
                        "shape": "keyword_argument", "default": ast.unparse(kw.value),
                        "business_default": ast.unparse(kw.value),
                        "sanctioned": (rel, kw.arg) in sanctioned,
                        "in_write_path": rules._g40_in_write_path(rel),
                        "callee": _callee(node),
                    })
    return sites


def collect_sites(scope: Path | None = None) -> list[dict]:
    """所有「形状 × 业务键」调用点，逐条标注是否在豁免表内、默认值是否业务值。"""
    sites: list[dict] = []
    for rel, source in _iter_files(scope):
        sites.extend(sites_from_source(rel, source))
    return sites


def key_set_divergence(scope: Path | None = None) -> list[dict]:
    """键集口径差异：统一到 business_keys 后，关键字实参/默认参数两档会多出的命中。

    这是 _G40_KEY_SET_GAP 的可枚举形态——差异本身不修（属业务修复），但必须数得出来。
    判据：truth_roots（111）里没有、business_keys（392）里有的键，落在实参/默认参数位置。
    """
    business_keys = rules._g40_business_keys()
    truth_roots = rules._g40_model_truth_roots()[0]
    vocab = rules._g40_business_vocab()
    gap_keys = business_keys - truth_roots
    rows: list[dict] = []
    for site in collect_sites(scope):
        if site["shape"] not in ("keyword_argument", "default_parameter"):
            continue
        if site["key"] not in gap_keys:
            continue
        if not site["in_write_path"]:
            continue
        rows.append(site)
    return rows


def key_shape_gaps(scope: Path | None = None) -> list[dict]:
    """键形态差异：.get 的键不是字符串字面量（元组 / f-string / 变量）时判据看不见的落点。

    `_detect_g40` 的 .get 分支要求 `args[0]` 是字符串字面量，元组键整条跳过。
    本票不改判据（那会在 backend/commands/finance_commands.py 新增 2 处命中，
    属扩基线，票面禁止）；改为在这里逐条枚举，让「结构上不可见」变成可计数。
    """
    business_keys = rules._g40_business_keys()
    sanctioned = rules._g40_sanction_pairs()
    rows: list[dict] = []
    for rel, source in _iter_files(scope):
        if not rules._g40_in_write_path(rel):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        local_names = rules._g40_local_names(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'get' and len(node.args) == 2):
                continue
            key_node = node.args[0]
            if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                continue
            guessed = rules._g40_business_default(node.args[1], local_names)
            if guessed is None:
                continue
            if isinstance(key_node, ast.Tuple):
                shape = 'tuple_key'
            elif isinstance(key_node, ast.JoinedStr):
                shape = 'fstring_key'
            else:
                shape = 'variable_key'
            rows.append({
                'path': rel, 'line': node.lineno, 'shape': shape,
                'key': ast.unparse(key_node), 'default': ast.unparse(node.args[1]),
                'business_default': guessed,
                'sanctioned': (rel, ast.unparse(key_node)) in sanctioned,
            })
    return rows


def three_counts(sites: list[dict]) -> dict[str, int]:
    """#208 口径的三档计数：豁免条目数 / 命中调用点数 / 其中默认值为业务值的调用点数。"""
    write_path = [s for s in sites if s["in_write_path"]]
    on_sanction = [s for s in write_path if s["sanctioned"]]
    return {
        "sanction_entries": len(rules._G40_DEFAULT_SANCTIONS),
        "hit_call_sites": len(on_sanction),
        "business_value_call_sites": sum(1 for s in on_sanction if s["business_default"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="业务值默认值取数入口审计（只读；判据与键集取自 tests/guard/rules.py）")
    parser.add_argument("--stats", action="store_true", help="只打印三档计数")
    parser.add_argument("--list", action="store_true", help="打印全部调用点明细")
    parser.add_argument("--scope", type=Path, default=None,
                        help="只扫该路径下的文件（正对照用；相对仓库根）")
    args = parser.parse_args(argv)

    if args.scope is not None:
        scope = args.scope if args.scope.is_absolute() else REPO_ROOT / args.scope
        if not scope.exists():
            print(f"--scope 指向的路径不存在：{scope}", file=sys.stderr)
            return 2
    else:
        scope = None

    sites = collect_sites(scope)
    counts = three_counts(sites)
    gap = key_set_divergence(scope)

    print("=" * 72)
    print("业务值默认值取数入口（#244）：判据与键集取自 tests/guard/rules.py，只读")
    print("=" * 72)
    print(f"豁免条目数                          : {counts['sanction_entries']}")
    print(f"命中调用点数（落在豁免 (文件,键) 上）: {counts['hit_call_sites']}")
    print(f"其中默认值为业务值的调用点数        : {counts['business_value_call_sites']}")
    print()
    print("按文件分布（命中调用点数 / 业务值）：")
    by_file = Counter()
    biz_by_file = Counter()
    for site in sites:
        if site["in_write_path"] and site["sanctioned"]:
            by_file[site["path"]] += 1
            if site["business_default"]:
                biz_by_file[site["path"]] += 1
    for path, total in sorted(by_file.items()):
        print(f"  {path:52s} {total:3d} / {biz_by_file[path]:3d}")

    print()
    print(f"键集口径差异（统一到 business_keys 后会多出的实参/默认参数命中）: {len(gap)}")
    gap_by_file = Counter(site["path"] for site in gap)
    gap_by_key = Counter(site["key"] for site in gap)
    for path, total in sorted(gap_by_file.items()):
        print(f"  {path:52s} {total:3d}")
    print("  按键：" + "，".join(f"{key}={n}" for key, n in gap_by_key.most_common()))

    shapes = key_shape_gaps(scope)
    print()
    print(f"键形态差异（.get 键非字符串字面量，判据看不见）: {len(shapes)}")
    shape_by_kind = Counter(row["shape"] for row in shapes)
    for kind, total in sorted(shape_by_kind.items()):
        print(f"  {kind:14s} {total:3d}")
    for row in sorted(shapes, key=lambda r: (r["path"], r["line"])):
        print(f"  {row['path']}:{row['line']} [{row['shape']}] {row['key']} = "
              f"{row['default']}（业务值 {row['business_default']}）")

    if args.stats:
        return 0

    if args.list or True:
        print()
        print("命中豁免的调用点明细：")
        for site in sorted((s for s in sites if s["in_write_path"] and s["sanctioned"]),
                           key=lambda s: (s["path"], s["line"], s["key"])):
            flag = "业务值" if site["business_default"] else "非业务值"
            print(f"  {site['path']}:{site['line']} [{site['shape']}] {site['key']} = "
                  f"{site['default']}（{flag}，{site['callee']}）")

    visible = [s for s in sites
               if s["in_write_path"] and not s["sanctioned"] and s["business_default"]]
    print()
    print(f"判据会直接报红的位置（不在豁免表内，G-40 已拦）：{len(visible)}")
    for site in sorted(visible, key=lambda s: (s["path"], s["line"], s["key"])):
        print(f"  {site['path']}:{site['line']} [{site['shape']}] {site['key']} = "
              f"{site['default']}（{site['callee']}）")

    if gap:
        print()
        print("键集口径差异明细（这些位置今天不红，统一键集后才会红）：")
        for site in sorted(gap, key=lambda s: (s["path"], s["line"], s["key"])):
            print(f"  {site['path']}:{site['line']} [{site['shape']}] {site['key']} = "
                  f"{site['default']}（{site['callee']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
