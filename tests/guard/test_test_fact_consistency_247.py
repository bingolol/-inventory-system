"""#247：用例给业务真相源字段传的实参，必须与该用例 fixture 的字段值一致。

背景：`tests/integration/test_engine_journal.py` 原来一边用追踪商品夹具
（`track_inventory_l3=True`）、一边给引擎传 `track_inventory=False`——测的是
「一个不存在的产品形态」，绿灯不代表真实路径。本用例把这条纪律钉成判据。

**为什么只做「同文件 fixture ↔ 实参」这一档**：跨文件数据流（实参里是
`product_id=1` 裸字面量、对象在 helper 或别的文件里创建）需要全程序数据流分析；
而且有些用例**故意**造不一致来测拒绝路径（#241 的缺值用例），自动判会误伤正当反例。
所以判据只覆盖能静态确定的那一档，其余进人工审查清单。
"""
import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# 业务真相源字段：引擎按它决定走不走 COGS / 取数路径
TRUTH_FIELDS = {'track_inventory'}
# 创建对象时承载同名语义的列名
OBJECT_COLUMNS = {'track_inventory': 'track_inventory_l3'}


def _fixture_truth_values(tree) -> dict:
    """fixture 里 Product(...) 的真相源字段值：{fixture 名: {字段: 值}}。"""
    result = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        values = {}
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and getattr(sub.func, 'id', '') == 'Product':
                for kw in sub.keywords:
                    for field, column in OBJECT_COLUMNS.items():
                        if kw.arg == column:
                            # 非字面量（如变量引用）无法静态定值，跳过该字段
                            if not isinstance(kw.value, ast.Constant):
                                continue
                            values[field] = kw.value.value
        if values:
            result[node.name] = values
    return result


def _inconsistencies(path: Path) -> list:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    fixtures = _fixture_truth_values(tree)
    problems = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith('test_')):
            continue
        used = {a.arg for a in node.args.args} & set(fixtures)
        if not used:
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Dict):
                continue
            for key, value in zip(sub.keys, sub.values):
                if not isinstance(key, ast.Constant) or key.value not in TRUTH_FIELDS:
                    continue
                if not isinstance(value, ast.Constant):
                    continue  # 非字面量无法静态定值
                actual = value.value
                for fixture_name in used:
                    expected = fixtures[fixture_name].get(key.value)
                    if expected is not None and actual != expected:
                        try:
                            where = path.relative_to(REPO_ROOT).as_posix()
                        except ValueError:
                            where = path.as_posix()  # 临时文件（正对照）不在仓库内
                        problems.append(
                            f'{where}::{node.name}: '
                            f'实参 {key.value}={actual} 但 fixture {fixture_name} 是 {expected}')
    return problems


def _candidate_files() -> list:
    return [p for p in (REPO_ROOT / 'tests').rglob('*.py')
            if p.name != Path(__file__).name]


def test_no_contradictory_truth_arguments():
    offenders = []
    for path in _candidate_files():
        try:
            offenders.extend(_inconsistencies(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
    assert not offenders, (
        '用例给业务真相源字段传了与 fixture 矛盾的实参（测的是不存在的形态）：\n'
        + '\n'.join(offenders)
    )


def test_the_guard_catches_a_planted_contradiction(tmp_path):
    """正对照：往临时文件里塞一处矛盾，判据必须报出来。"""
    probe = tmp_path / 'probe.py'
    probe.write_text(
        'import pytest\n'
        'from models import Product\n'
        '\n'
        '@pytest.fixture\n'
        'def product(db):\n'
        '    return Product(track_inventory_l3=True)\n'
        '\n'
        'def test_x(db, product):\n'
        '    source = {"items": [{"track_inventory": False}]}\n'
        '    return source\n',
        encoding='utf-8')
    problems = _inconsistencies(probe)
    assert problems, '正对照失败：矛盾实参没有被判出来'
    assert 'track_inventory=False' in problems[0], problems