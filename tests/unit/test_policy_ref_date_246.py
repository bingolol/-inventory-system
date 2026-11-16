"""#246：政策取档缺属期不再静默回落今天——回落时必须显式标记。

口径（§2.9）：`now()`/`today()` 回退禁止。但 #196 给附加税/增值税参考计算留了
「不传属期按今天」的用途，所以本票的做法是**保留回落、但让回落可观测**：
返回值带 `ref_date_assumed`，上层能分辨「按真实属期算的」与「按今天算的」。

同时「报税取档」入口（resolve_small_scale_vat_policy）保持缺值即拒。
"""
from datetime import date

from decimal import Decimal
import pytest

from errors import BusinessError, ErrorCode
from policy.entity_profile import build_profile
from policy.income_tax_facts import load_income_tax_facts
from policy.surcharge_facts import load_surcharge_facts
from policy.vat_facts import resolve_small_scale_vat_policy


class _FakeAccount:
    """build_profile 只需要 taxpayer_type_l3 / type / surcharge_halved_l3 三个属性。"""
    taxpayer_type_l3 = "small_scale"
    type = "company"
    surcharge_halved_l3 = False
    urban_tax_rate_tier_l3 = "city"


class Test报税取档缺属期即拒:
    def test_小规模增值税取档缺属期被拒(self):
        with pytest.raises(BusinessError) as caught:
            resolve_small_scale_vat_policy()
        assert caught.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert "所属期" in caught.value.message, caught.value.message

    def test_传属期能取到档(self):
        """2025-12-31 必须落到 2023—2025 那一档，不是任意一档。

        只断 `policy is not None` 时，取到错档也绿。
        """
        policy = resolve_small_scale_vat_policy(date(2025, 12, 31))
        assert policy is not None
        assert policy.effective_from <= date(2025, 12, 31) <= policy.effective_to, (
            f"属期不在档位区间内：{policy.effective_from} ~ {policy.effective_to}")
        # 2023—2025 档：季度 30 万含本数免征
        assert policy.quarterly_threshold == Decimal("300000.00"), policy.quarterly_threshold
        assert policy.exemption_includes_threshold is True, policy


class Test参考计算回落可观测:
    def test_附加税不传属期时标记为按今天(self):
        facts = load_surcharge_facts(urban_tier="city")
        assert facts.ref_date_assumed is True, facts

    def test_附加税传属期时不标记(self):
        facts = load_surcharge_facts(date(2026, 6, 30), urban_tier="city")
        assert facts.ref_date_assumed is False, facts
        assert facts.ref_date == date(2026, 6, 30)

    def test_所得税不传属期时标记为按今天(self):
        facts = load_income_tax_facts()
        assert facts.ref_date_assumed is True, facts

    def test_所得税传属期时不标记(self):
        """标记位与日期必须一致：只断标记位时，两者可以不一致而不被发现。"""
        facts = load_income_tax_facts(date(2026, 6, 30))
        assert facts.ref_date_assumed is False, facts
        assert facts.ref_date == date(2026, 6, 30), facts.ref_date


class Test画像回落可观测:
    def test_画像不传属期时标记为按今天(self):
        profile = build_profile(_FakeAccount())
        assert profile.ref_date_assumed is True, profile

    def test_画像传属期时不标记(self):
        profile = build_profile(_FakeAccount(), date(2026, 6, 30))
        assert profile.ref_date_assumed is False, profile
        assert profile.effective_date == date(2026, 6, 30)