"""#248 D3/D2 不变量：未建账附录名单与报表前缀聚合的防漂移判据。

按账套派生期望（#36 catalog 做法）：期望不靠名单自己声称，而由
「报表实际引用的科目 − 账套播种清单」推导，名单与推导结果漂移即红。
前缀聚合不变量：D2 修法允许同一取数来源的编码清单里出现互为前缀的编码时，
同一笔分录会被算两遍（#211/#203 同族事故），这里按全部报表定义静态扫死。
"""
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.cash_flow import CASH_FLOW
from reports.definitions.income_statement import INCOME_STATEMENT
from reports.dsl import Formula

from account_codes import (
    APPENDIX_UNSEEDED_ACCOUNTS,
    CHART_OF_ACCOUNTS,
    INVENTORY_COMPONENT_CODES,
)


def _source_codes(source, field_map, seen):
    """从字段取数声明收集总账科目编码；结构上解析不出科目返回 None。

    与 crud/finance/cwbb_xqykjzz.py 的 _source_account_codes 同一判据形状；
    这里独立成测试侧实现，拼装侧改坏时本文件按定义原文照扫，不会跟着瞎。
    """
    if id(source) in seen:
        return []
    seen.add(id(source))
    formula = source.formula
    if formula == Formula.COMPOSITE:
        return [code for part in source.parts for code in part.codes]
    if formula in (Formula.CUM_BALANCE, Formula.CUM_CREDIT, Formula.PERIOD_NET):
        return list(source.codes)
    if formula == Formula.DUAL_SOURCE:
        codes = []
        for sub in (source.primary, source.secondary):
            if sub is None:
                continue
            sub_codes = _source_codes(sub, field_map, seen)
            if sub_codes is None:
                return None
            codes.extend(sub_codes)
        return codes
    if formula == Formula.SUM_FIELDS:
        codes = []
        for dep in source.deps:
            dep_field = field_map.get(dep)
            if dep_field is None:
                return None
            dep_codes = _source_codes(dep_field.source, field_map, seen)
            if dep_codes is None:
                return None
            codes.extend(dep_codes)
        return codes
    return None


def _referenced_account_codes():
    """全部报表定义引用的总账科目编码（含存货组成这条 escape hatch 的声明）。"""
    codes = []
    for report in (BALANCE_SHEET, INCOME_STATEMENT, CASH_FLOW):
        field_map = {f.key: f for f in report}
        for f in report:
            walked = _source_codes(f.source, field_map, set())
            if walked is None:
                # escape hatch 等无科目声明的公式：报表定义层无法枚举科目，
                # 由 account_codes 的组成声明补充（当前只有存货组成一处）
                continue
            codes.extend(walked)
    codes.extend(INVENTORY_COMPONENT_CODES)
    return codes


def test_appendix_unseeded_list_matches_report_references_minus_chart():
    """名单 = 报表引用科目 − 账套播种清单，按账套派生期望，漂移即红。"""
    chart_codes = {code for code, _name, _atype in CHART_OF_ACCOUNTS}
    expected = {code for code in _referenced_account_codes() if code not in chart_codes}
    listed = {code for code, _name in APPENDIX_UNSEEDED_ACCOUNTS}
    assert listed == expected, (
        f"APPENDIX_UNSEEDED_ACCOUNTS 与账套派生期望不一致："
        f"多登记 {sorted(listed - expected)}，漏登记 {sorted(expected - listed)}"
    )


def test_appendix_unseeded_codes_are_never_seeded_into_chart():
    """名单自称「未建账」：与 CHART_OF_ACCOUNTS 必须互斥，混入即播种撒谎。"""
    chart_codes = {code for code, _name, _atype in CHART_OF_ACCOUNTS}
    listed = {code for code, _name in APPENDIX_UNSEEDED_ACCOUNTS}
    assert not listed & chart_codes, sorted(listed & chart_codes)


def test_no_prefix_related_codes_inside_one_source():
    """同一取数来源的编码清单不得互为前缀：前缀聚合会把同一笔分录算两遍。"""
    offenders = []
    for report_name, report in (("balance_sheet", BALANCE_SHEET),
                                ("income_statement", INCOME_STATEMENT),
                                ("cash_flow", CASH_FLOW)):
        field_map = {f.key: f for f in report}
        for f in report:
            for source_group in _iter_code_groups(f.source, field_map, set()):
                unique = sorted(set(source_group))
                for index, code in enumerate(unique):
                    for other in unique[index + 1:]:
                        if other.startswith(code):
                            offenders.append((report_name, f.key, code, other))
    assert not offenders, offenders


def _iter_code_groups(source, field_map, seen):
    """逐个取数来源吐出它的编码清单（用于「来源内互为前缀」检查）。"""
    if id(source) in seen:
        return
    seen.add(id(source))
    formula = source.formula
    if formula == Formula.COMPOSITE:
        for part in source.parts:
            yield list(part.codes)
    elif formula in (Formula.CUM_BALANCE, Formula.CUM_CREDIT,
                     Formula.PERIOD_NET, Formula.CLASSIFIED_SUM):
        yield list(source.codes)
    elif formula == Formula.DUAL_SOURCE:
        for sub in (source.primary, source.secondary):
            if sub is not None:
                yield from _iter_code_groups(sub, field_map, seen)
    elif formula == Formula.SUM_FIELDS:
        for dep in source.deps:
            dep_field = field_map.get(dep)
            if dep_field is not None:
                yield from _iter_code_groups(dep_field.source, field_map, seen)
