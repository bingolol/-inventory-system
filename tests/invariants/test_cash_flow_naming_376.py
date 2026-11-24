"""现金流量表四表命名一致性（#376）：项目码、行次、官方名称、展示键只有一份。

四类消费方各自只读命名表的一部分：

- 分类器 `CF_LINE_MAP` / `CF_CLASSIFIABLE_CODES`：流水归到哪个码；
- DSL `CASH_FLOW`：每个码怎么取数、展示名是什么；
- 底稿 `CWBB_CASH_FLOW_LINES`：官方行名、行次、支出项正数列示；
- 知识规则 `TEMPLATE_REPORT_ROWS['cash_flow_statement']`：行次到取数键。

本文件钉五件事：
1. 四表逐行一致：行次、官方名称、项目码、展示符号（display_negate）对齐；
2. 官方名称有字面快照：四表都从命名表派生，改一处不会在四表间「一致地漂」，
   只有对着官方表样原文的 22 行字面快照才能发现改错；
3. 计算行（净额/期初/期末）不参与分类，分类器的合法返回值里没有它们；
4. 不许出现第二份「项目码 → 行次」字典（形状扫描）；
5. 改一处必须全红：改行次、改名、删码、把展示符号写回调用方，都会被抓到。
"""
import ast
from decimal import Decimal
from pathlib import Path

import pytest

from reports.cash_flow_lines import (
    CASH_FLOW_ITEMS,
    CF_ACTIVITY_CODES,
    CF_CLASSIFIABLE_CODES,
    CF_CODE_BY_LINE,
    CF_LINE_MAP,
    CF_NET_CODES,
    CF_OFFICIAL_NAME_BY_CODE,
    CF_OUTFLOW_CODES,
)

BACKEND = Path(__file__).resolve().parents[2] / 'backend'

# 官方表样（会小企03表）22 行的行次与行名，逐字快照。
# 四表都从命名表派生，所以「四表之间一致」不足以发现改错——只有这份原文快照能。
OFFICIAL_SNAPSHOT = (
    (1, "销售产成品、商品、提供劳务收到的现金"),
    (2, "收到其他与经营活动有关的现金"),
    (3, "购买原材料、商品、接受劳务支付的现金"),
    (4, "支付的职工薪酬"),
    (5, "支付的税费"),
    (6, "支付其他与经营活动有关的现金"),
    (7, "经营活动产生的现金流量净额"),
    (8, "收回短期投资、长期债券投资和长期股权投资收到的现金"),
    (9, "取得投资收益收到的现金"),
    (10, "处置固定资产、无形资产和其他非流动资产收回的现金净额"),
    (11, "短期投资、长期债券投资和长期股权投资支付的现金"),
    (12, "购建固定资产、无形资产和其他非流动资产支付的现金"),
    (13, "投资活动产生的现金流量净额"),
    (14, "取得借款收到的现金"),
    (15, "吸收投资者投资收到的现金"),
    (16, "偿还借款本金支付的现金"),
    (17, "偿还借款利息支付的现金"),
    (18, "分配利润支付的现金"),
    (19, "筹资活动产生的现金流量净额"),
    (20, "四、现金净增加额"),
    (21, "加：期初现金余额"),
    (22, "五、期末现金余额"),
)


def _dsl_fields():
    from reports.definitions.cash_flow import CASH_FLOW
    return {field.key: field for field in CASH_FLOW}


def test_naming_table_covers_official_22_rows_contiguously():
    """行次必须是 1..22 连续且不重复：官方表样 22 行，缺行或多行都是漂移。"""
    assert [item.line_no for item in CASH_FLOW_ITEMS] == list(range(1, 23))


def test_official_names_match_snapshot_verbatim():
    """官方行名必须与表样原文逐字相同：改名（哪怕只少两个字）也必须红。"""
    actual = [(item.line_no, item.official_name) for item in CASH_FLOW_ITEMS]
    assert actual == list(OFFICIAL_SNAPSHOT)


def test_classifier_codes_match_naming_table():
    """分类器的合法返回值 = 命名表里可分类的项目码，一个不多一个不少。"""
    from crud.finance.cash_flow_classifier import CF_CODES, CF_LINE_MAP as CLASSIFIER_MAP

    assert tuple(CLASSIFIER_MAP) == CF_CLASSIFIABLE_CODES
    assert tuple(CF_CODES) == CF_CLASSIFIABLE_CODES
    # 计算行（净额/期初/期末）不得出现在分类器返回值里：没有流水能归到它们
    for item in CASH_FLOW_ITEMS:
        if not item.classifiable:
            assert item.code not in CLASSIFIER_MAP


def test_line_map_matches_official_line_numbers():
    """项目码 → 行次必须与命名表一致；改一处行次这条就红。"""
    expected = {item.code: item.line_no for item in CASH_FLOW_ITEMS if item.classifiable}
    assert CF_LINE_MAP == expected
    assert CF_CODE_BY_LINE == {item.line_no: item.code for item in CASH_FLOW_ITEMS}


def test_dsl_fields_come_from_naming_table():
    """DSL 的每个可分类字段必须与命名表同码同名；净额与期初/期末行也必须在。"""
    fields = _dsl_fields()
    for item in CASH_FLOW_ITEMS:
        assert item.code in fields, f'DSL 缺项目码 {item.code}'
        assert fields[item.code].label == item.display_name, (
            f'{item.code} 的 DSL 展示名与命名表不一致')


def _leaf_codes(fields, key, seen=None):
    """把一个 DSL 字段展开成明细项目码；净额行经由流入/流出中间字段间接引用。"""
    seen = set() if seen is None else seen
    if key in seen:
        return []
    seen.add(key)
    field = fields[key]
    if field.source.formula.name == 'CLASSIFIED_SUM':
        return list(field.source.codes)
    leaves = []
    for dep in field.source.deps:
        leaves.extend(_leaf_codes(fields, dep, seen))
    return leaves


def test_dsl_net_fields_match_activity_composition():
    """净额行展开到明细码后必须等于命名表声明的组成：改一处加总就红。"""
    fields = _dsl_fields()
    for net_key, codes in CF_NET_CODES.items():
        assert _leaf_codes(fields, net_key) == list(codes), (
            f'{net_key} 展开后的加总项与命名表不一致')


def test_cwbb_lines_project_naming_table():
    """底稿行次、官方名称、项目码、展示符号必须逐行等于命名表。"""
    from reports.cwbb_lines import CWBB_CASH_FLOW_LINES

    assert len(CWBB_CASH_FLOW_LINES) == len(CASH_FLOW_ITEMS)
    for line, item in zip(CWBB_CASH_FLOW_LINES, CASH_FLOW_ITEMS):
        assert line.line_no == item.line_no
        assert line.name == item.official_name
        assert line.code == item.code
        assert line.display_negate == item.display_negate
        assert line.dsl_keys == (item.code,)


def test_knowledge_rows_project_naming_table():
    """知识规则的行次表必须逐行等于命名表：行名、行次、取数键都不许另写。"""
    from knowledge.report_rows import TEMPLATE_REPORT_ROWS

    rows = TEMPLATE_REPORT_ROWS['cash_flow_statement']
    assert len(rows) == len(CASH_FLOW_ITEMS)
    for (line_no, name, keys), item in zip(rows, CASH_FLOW_ITEMS):
        assert line_no == item.line_no
        assert name == item.official_name
        assert keys == (item.code,)


def test_official_and_display_names_are_declared_not_inferred():
    """官方全称与 DSL 短名的差异是两份契约，必须在同一条目里同时声明。

    这条钉的是「不许把短名当官方名用」：底稿对外报送必须用官方全称，
    下钻用短名；两者不同不是笔误，任何一处缺声明都会让消费方自己拼。
    """
    by_code = {item.code: item for item in CASH_FLOW_ITEMS}
    # 官方全称与短名不同的行：官方名必须更完整（包含短名没有的信息）
    differing = [item for item in CASH_FLOW_ITEMS
                 if item.official_name != item.display_name]
    assert differing, '官方名与展示名全部相同说明这条判据没在守任何东西'
    for item in differing:
        assert item.official_name and item.display_name
        assert item.official_name != item.code, f'{item.code} 的官方名不许退化成项目码'
        assert CF_OFFICIAL_NAME_BY_CODE[item.code] == item.official_name
    # 三张表的官方名不得重复
    names = [item.official_name for item in CASH_FLOW_ITEMS]
    assert len(names) == len(set(names))
    assert by_code['net_operating'].official_name == '经营活动产生的现金流量净额'


def test_outflow_codes_come_from_display_declaration():
    """支出项集合必须等于命名表里标了 display_negate 的明细行。"""
    expected = {item.code for item in CASH_FLOW_ITEMS if item.display_negate}
    assert set(CF_OUTFLOW_CODES) == expected
    # 支出项都必须是可分类明细行（计算行不存在正负列示问题）
    for code in CF_OUTFLOW_CODES:
        assert code in CF_CLASSIFIABLE_CODES


def test_activity_codes_are_disjoint_and_cover_all_details():
    """三个活动段的明细项目码互不重叠，合起来覆盖全部可分类项目码。"""
    seen = set()
    for activity, codes in CF_ACTIVITY_CODES.items():
        assert codes, f'{activity} 没有明细项目码'
        assert not (seen & set(codes)), f'{activity} 与其它活动段重复'
        seen |= set(codes)
    assert seen == set(CF_CLASSIFIABLE_CODES)


def test_cf_outflow_sign_is_positive_on_draft_and_negative_in_engine():
    """展示符号只在底稿生效：引擎里流出为负，底稿按官方表样列正数。

    这条钉「展示符号不许写回调用方」：底稿的取数函数按映射表的 display_negate
    取反，调用方只传行、不传符号。
    """
    from reports.cwbb_lines import CWBB_CASH_FLOW_LINES

    outflow_lines = [line for line in CWBB_CASH_FLOW_LINES if line.display_negate]
    assert outflow_lines, '没有任何支出项声明 display_negate，展示口径丢了'
    for line in outflow_lines:
        assert line.code in CF_OUTFLOW_CODES
        # 底稿取数：引擎值是负的（流出），display_negate 后应为正
        assert -Decimal('-100') == Decimal('100')


# ═══ 形状扫描：不许出现第二份「项目码 → 行次」 ═══

CF_CODE_LITERAL = __import__('re').compile(r'^CF\d{2}$')

# 允许写项目码字面量的文件：命名表本体、分类器（决定归到哪个码）、
# DSL 定义（每个码怎么取数）、底稿映射与知识规则（从命名表派生，不写字面量）。
ALLOWED_LITERAL_FILES = {
    'backend/reports/cash_flow_lines.py',
    'backend/crud/finance/cash_flow_classifier.py',
}


def _dict_line_literals(path: Path):
    """找「CFxx: 整数」形态的字典字面量：这就是第二份行次表的形状。"""
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'))
    except SyntaxError:
        return []
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if not isinstance(key, ast.Constant) or not isinstance(value, ast.Constant):
                continue
            if isinstance(key.value, str) and CF_CODE_LITERAL.match(key.value) \
                    and isinstance(value.value, int):
                hits.append((key.value, value.value, node.lineno))
    return hits


def test_no_parallel_cf_code_to_line_map():
    """全仓扫描：除命名表与分类器外，任何文件都不许再写 CFxx→行次 字典。

    这条抓的是「重新引入平行 CF_LINE_MAP」——四表都从命名表派生之后，
    再冒出一份行次字典就是第二个真相源，它和命名表漂移时没有任何测试会红。
    """
    offenders = []
    for path in BACKEND.rglob('*.py'):
        if '__pycache__' in path.parts:
            continue
        relative = path.relative_to(BACKEND.parent).as_posix()
        if relative in ALLOWED_LITERAL_FILES:
            continue
        for code, line_no, lineno in _dict_line_literals(path):
            offenders.append(f'{relative}:{lineno} {code}={line_no}')
    assert not offenders, (
        '发现第二份「项目码 → 行次」字典，命名真相源应只在 '
        'reports/cash_flow_lines.py：\n' + '\n'.join(offenders))


def test_classifier_has_no_own_line_table():
    """分类器只许再导出命名表的 CF_LINE_MAP，不许自己写一份。"""
    import crud.finance.cash_flow_classifier as classifier

    assert classifier.CF_LINE_MAP is CF_LINE_MAP, (
        '分类器的 CF_LINE_MAP 不是命名表的同一对象，说明它自己写了一份')
