"""科目代码真相源一致性：命名常量与账套播种清单双向锁定。"""
import re

import account_codes


def _module_code_constants():
    """收集模块内 UPPER_SNAKE 科目码常量（排除 CHART_OF_ACCOUNTS 与派生 pattern）。"""
    return {
        name: value for name, value in vars(account_codes).items()
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", name)
        and isinstance(value, str)
        and not name.endswith("_PATTERN")
        and name != "__doc__"
    }


def test_constants_are_digit_codes():
    """科目常量值必须是 4-6 位纯数字串。

    原名字叫 ..._with_chinese_annotations，但正文只校验数字格式，
    没有任何断言涉及中文注释——名字里的那半句没有对应判据，已去掉。
    """
    for name, value in _module_code_constants().items():
        assert re.fullmatch(r"[0-9]{4,6}", value), (name, value)


def test_every_chart_entry_has_a_constant_with_matching_code():
    constants = _module_code_constants()
    constant_codes = {value for value in constants.values()}
    chart_codes = {code for code, _name, _atype in account_codes.CHART_OF_ACCOUNTS}
    missing = chart_codes - constant_codes
    assert not missing, f"账套科目缺命名常量: {sorted(missing)}"


def test_derived_patterns_match_their_truth_sets():
    """派生 pattern 必须与对应业务子集同步，防止常量与校验口径漂移。"""
    assert account_codes.GAIN_ACCOUNT_PATTERN == (
        "^(?:" + "|".join(account_codes.GAIN_ACCOUNT_CODES) + ")$")
    for code in account_codes.GAIN_ACCOUNT_CODES:
        assert re.fullmatch(account_codes.GAIN_ACCOUNT_PATTERN, code), code
    assert account_codes.INVENTORY_ACCOUNT_PATTERN == (
        "^(?:" + "|".join(account_codes.INVENTORY_ACCOUNT_CODES) + ")$")
    for code in account_codes.INVENTORY_ACCOUNT_CODES:
        assert re.fullmatch(account_codes.INVENTORY_ACCOUNT_PATTERN, code), code


def test_every_constant_exists_in_chart():
    chart = {code: (name, atype) for code, name, atype in account_codes.CHART_OF_ACCOUNTS}
    for name, value in _module_code_constants().items():
        assert value in chart, f"常量 {name}={value} 不在账套清单中，属平行真相源"


def test_chart_codes_unique_and_types_valid():
    codes = [code for code, _name, _atype in account_codes.CHART_OF_ACCOUNTS]
    assert len(codes) == len(set(codes)), "账套清单存在重复科目编码"
    valid_types = {"asset", "asset_receivable", "asset_prepaid", "asset_contra",
                   "liability", "liability_payable", "liability_advance",
                   "equity", "income", "expense"}
    for _code, _name, atype in account_codes.CHART_OF_ACCOUNTS:
        assert atype in valid_types, atype
