"""#480 历史只读清单：纯函数口径单元测试。"""
from datetime import date
from decimal import Decimal

import pytest

from errors import BusinessError
from services.history_replay import (
    _balance_row,
    _expected_balances,
    _lifecycle_sets,
    _month_bounds,
    _month_range,
    _parse_month,
)

BANK_GROUP = {
    "key": "bank",
    "label": "银行存款",
    "codes": ("1002",),
    "normal_credit": False,
    "category": "gl_bank_balance",
    "skip_object": "总账资金余额",
}
PAYABLE_GROUP = {
    "key": "payable",
    "label": "应付账款",
    "codes": ("2202",),
    "normal_credit": True,
    "category": "gl_payable_balance",
    "skip_object": "应付账款总账核对",
}


def test_月份解析与边界():
    assert _parse_month("2026-02") == (2026, 2)
    assert _month_bounds(2026, 2) == (date(2026, 2, 1), date(2026, 2, 28))
    assert _month_bounds(2024, 2) == (date(2024, 2, 1), date(2024, 2, 29))
    assert _month_range((2025, 11), (2026, 2)) == [
        (2025, 11), (2025, 12), (2026, 1), (2026, 2),
    ]


def test_非法月份格式报校验错误():
    with pytest.raises(BusinessError) as exc:
        _parse_month("2026-13")
    assert exc.value.code.value == "HISTORY_REPLAY_INVALID"
    assert "YYYY-MM" in exc.value.data["details"]


def test_生命周期区分新增结转与已更正():
    assert _lifecycle_sets(
        {"b", "a", "d"}, {"d", "c", "b"},
    ) == {
        "new": ["a"],
        "carried_over": ["b", "d"],
        "corrected": ["c"],
    }
    assert _lifecycle_sets(set(), {"c"}) == {
        "new": [], "carried_over": [], "corrected": ["c"],
    }
    assert _lifecycle_sets({"x"}, set()) == {
        "new": ["x"], "carried_over": [], "corrected": [],
    }


def test_余额三要素比较_资产科目多计():
    row = _balance_row(
        BANK_GROUP,
        {
            "opening_debit": Decimal("0"), "opening_credit": Decimal("0"),
            "debit": Decimal("202.00"), "credit": Decimal("0"),
        },
        {"checked": True, "expected": Decimal("0"), "reason": None, "evidence_identity": "independent"},
        {"checked": True, "expected": Decimal("0"), "reason": None, "evidence_identity": "independent"},
        previous_closing=Decimal("0"),
    )
    assert row["opening"] == "0.00"
    assert row["debit"] == "202.00"
    assert row["credit"] == "0.00"
    assert row["movement"] == "202.00"
    assert row["closing"] == "202.00"
    assert row["expected_opening"] == "0.00"
    assert row["expected_movement"] == "0.00"
    assert row["expected_closing"] == "0.00"
    assert row["opening_difference"] == "0.00"
    assert row["movement_difference"] == "202.00"
    assert row["closing_difference"] == "202.00"
    assert row["has_difference"] is True
    assert row["difference_direction"] == "overstated"
    assert row["difference_direction_label"] == "多计"
    assert row["checked"] is True
    assert row["check_skipped_reason"] is None
    assert row["evidence_identity"] == "independent"
    assert row["continuity"] == {
        "previous_closing": "0.00",
        "opening_equals_previous_closing": True,
        "closing_equals_opening_plus_movement": True,
        "evidence_identity": "self_evident",
    }


def test_余额三要素比较_贷方科目按正常方向():
    row = _balance_row(
        PAYABLE_GROUP,
        {
            "opening_debit": Decimal("0"), "opening_credit": Decimal("100.00"),
            "debit": Decimal("0"), "credit": Decimal("50.00"),
        },
        {"checked": True, "expected": Decimal("100.00"), "reason": None},
        {"checked": True, "expected": Decimal("150.00"), "reason": None},
        previous_closing=Decimal("100.00"),
    )
    assert row["opening"] == "100.00"
    assert row["movement"] == "50.00"
    assert row["closing"] == "150.00"
    assert row["expected_movement"] == "50.00"
    assert row["has_difference"] is False
    assert row["difference_direction"] is None
    assert row["continuity"]["opening_equals_previous_closing"] is True


def test_余额比较_更正月份期初与发生额有差异而期末归零():
    row = _balance_row(
        BANK_GROUP,
        {
            "opening_debit": Decimal("202.00"), "opening_credit": Decimal("0"),
            "debit": Decimal("0"), "credit": Decimal("202.00"),
        },
        {"checked": True, "expected": Decimal("0"), "reason": None},
        {"checked": True, "expected": Decimal("0"), "reason": None},
        previous_closing=Decimal("202.00"),
    )
    assert row["opening"] == "202.00"
    assert row["movement"] == "-202.00"
    assert row["closing"] == "0.00"
    assert row["opening_difference"] == "202.00"
    assert row["movement_difference"] == "-202.00"
    assert row["closing_difference"] == "0.00"
    assert row["has_difference"] is True
    assert row["difference_direction"] == "understated"


def test_应有余额取差异项应有值_核对被跳过时标未核():
    gl_closing = {
        "cash": Decimal("0"), "bank": Decimal("0"), "inventory": Decimal("0"),
        "receivable": Decimal("0"), "payable": Decimal("0"),
    }
    reason = "总账应收存在其他来源（expense），本次只核对订单、退货与收款的明细一致性"
    result = {
        "items": [
            {"category": "gl_bank_balance", "expected_value": "0.00", "evidence_identity": "independent"},
            {"category": "gl_payable_balance", "expected_value": None},
        ],
        "object_results": [{
            "category": "inventory_gl_value",
            "outcome": "matched",
            "evidence_identity": "independent",
            "scope": "按商品独立重算的库存剩余价值合计，与总账存货余额比较",
            "expected": "100.00",
            "actual": "100.00",
            "as_of": "2026-06-30",
        }],
        "coverage": {
            "skipped": [{"object": "应收账款总账核对", "reason": reason}],
        },
    }
    expected = _expected_balances(result, gl_closing, month_end="2026-06-30")
    assert expected["bank"] == {
        "checked": True, "expected": Decimal("0.00"), "reason": None,
        "evidence_identity": "independent",
    }
    # 尚未接通独立应有数的科目组保留原展示语义，但标同源自证
    assert expected["cash"] == {
        "checked": True, "expected": Decimal("0"), "reason": None,
        "evidence_identity": "self_evident",
    }
    assert expected["inventory"] == {
        "checked": True, "expected": Decimal("100.00"), "reason": None,
        "evidence_identity": "independent",
    }
    assert expected["receivable"] == {
        "checked": False, "expected": None, "reason": reason,
        "evidence_identity": "not_checked",
    }
    assert expected["payable"] == {
        "checked": False, "expected": None, "reason": "差异项缺少应有值，无法比较",
        "evidence_identity": "not_checked",
    }


def test_总账存货无独立相符证据时不按实际总账自证():
    gl_closing = {
        "cash": Decimal("0"), "bank": Decimal("0"), "inventory": Decimal("120.00"),
        "receivable": Decimal("0"), "payable": Decimal("0"),
    }
    base_evidence = {
        "category": "inventory_gl_value",
        "outcome": "matched",
        "evidence_identity": "independent",
        "scope": "按商品独立重算的库存剩余价值合计，与总账存货余额比较",
        "expected": "100.00",
        "actual": "100.00",
        "as_of": "2026-06-30",
    }
    for evidence in (
        None,
        {**base_evidence, "evidence_identity": "self_evident"},
        {**base_evidence, "as_of": "2026-05-31"},
        {**base_evidence, "scope": ""},
        {**base_evidence, "expected": None},
    ):
        result = {
            "items": [],
            "object_results": [evidence] if evidence is not None else [],
            "coverage": {"skipped": []},
        }
        expected = _expected_balances(result, gl_closing, month_end="2026-06-30")
        assert expected["inventory"]["checked"] is False, evidence
        assert expected["inventory"]["expected"] is None
        assert expected["inventory"]["evidence_identity"] == "not_checked"
        assert "独立相符证据" in expected["inventory"]["reason"]


def test_核对被跳过不补零且标未核():
    reason = "本账本尚未建总账"
    row = _balance_row(
        BANK_GROUP,
        {
            "opening_debit": Decimal("0"), "opening_credit": Decimal("0"),
            "debit": Decimal("0"), "credit": Decimal("0"),
        },
        {"checked": False, "expected": None, "reason": reason},
        {"checked": False, "expected": None, "reason": reason},
        previous_closing=Decimal("0"),
    )
    assert row["checked"] is False
    assert row["expected_opening"] is None
    assert row["expected_movement"] is None
    assert row["expected_closing"] is None
    assert row["opening_difference"] is None
    assert row["closing_difference"] is None
    assert row["has_difference"] is False
    assert row["evidence_identity"] == "not_checked"
    assert row["check_skipped_reason"] == reason


def test_balance_mixed_sources_do_not_claim_independent_movement():
    row = _balance_row(
        BANK_GROUP,
        {"opening_debit": Decimal("100"), "opening_credit": Decimal("0"),
         "debit": Decimal("50"), "credit": Decimal("0")},
        {"checked": True, "expected": Decimal("100"), "reason": None,
         "evidence_identity": "self_evident"},
        {"checked": True, "expected": Decimal("150"), "reason": None,
         "evidence_identity": "independent"},
        previous_closing=Decimal("100"),
    )
    assert row["opening"] == "100.00"
    assert row["closing"] == "150.00"
    assert row["evidence_identity"] == "mixed"
    assert row["evidence_by_measure"] == {
        "opening": "self_evident", "closing": "independent", "movement": "mixed",
    }
    assert row["continuity"]["evidence_identity"] == "self_evident"
