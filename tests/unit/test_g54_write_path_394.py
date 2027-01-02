"""G-54 写路径改造的回归测试（#394）

钉住「金额缺值不得当 0」在写路径上的具体行为：改回默认值必须让用例红。

运行：pytest tests/unit/test_g54_write_path_394.py -v
"""
from datetime import date
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode


class TestDisposalPriceRequired:
    """固定资产处置价：缺值不能当 0（会让整笔资产按全损记账）。"""

    def test_引擎缺处置价报错(self, db):
        """必须造出真实资产：否则先抛 FIXED_ASSET_NOT_FOUND，测不到校验本身。"""
        import models
        from engine_fixed_asset import FixedAssetEngine

        asset = models.FixedAsset(
            account_id=1, name="虚构测试设备", asset_code="G54-TEST-001",
            category="电子设备", original_value_l1=Decimal("10000"),
            salvage_rate_l3=Decimal("0.05"), useful_life_l3=5,
            depreciation_method_l3="年限平均法",
            accumulated_depreciation_l4=Decimal("2000"),
            start_date_l1=date(2025, 1, 1), status="在用",
        )
        db.add(asset)
        db.commit()

        eng = FixedAssetEngine(db, account_id=1)
        with pytest.raises(BusinessError) as exc:
            eng.record_disposal(asset_id=asset.id, disposal_price=None,
                                disposal_date=date(2026, 6, 30))
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert "处置价格" in exc.value.message

    def test_凭证构造器要求处置价必填(self, db):
        """engine_journal 的 _build_asset_disposal 走 _check_required。"""
        from services.journal_layout import JournalLayoutBuilder
        from accounting_engine import AccountingError
        eng = JournalLayoutBuilder(db)
        source = {
            "original_value": Decimal("10000"),
            "accumulated_depreciation": Decimal("2000"),
            "net_value": Decimal("8000"),
            # 故意不给 disposal_price
            "asset_account_code": "1601",
            "contra_account_code": "1602",
        }
        with pytest.raises(AccountingError) as exc:
            eng._build_asset_disposal(source)
        assert "disposal_price" in str(exc.value)

    def test_显式传0是合法的无偿处置(self, db):
        """无偿处置/报废是真实业务，显式传 0 必须能过必填校验。"""
        from services.journal_layout import JournalLayoutBuilder
        eng = JournalLayoutBuilder(db)
        source = {
            "original_value": Decimal("10000"),
            "accumulated_depreciation": Decimal("2000"),
            "net_value": Decimal("8000"),
            "disposal_price": Decimal("0"),   # 显式：确实无偿
            "asset_account_code": "1601",
            "contra_account_code": "1602",
        }
        lines, tag, meta = eng._build_asset_disposal(source)
        assert tag == "FA"
        # 无偿处置：diff = 0 - 8000 = -8000，进营业外支出
        assert any(line.get("debit") == Decimal("8000") for line in lines)


class TestAssetPurchaseTaxRequired:
    def test_资产采购缺税额报错(self, db):
        from services.journal_layout import JournalLayoutBuilder
        from accounting_engine import AccountingError
        eng = JournalLayoutBuilder(db)
        source = {"original_value": Decimal("5000"), "asset_id": 1}
        with pytest.raises(AccountingError) as exc:
            eng._build_asset_purchase(source, "1601")
        assert "tax_amount" in str(exc.value)


class TestPurchaseReturnTaxRequired:
    def test_采购退货缺退税额报错(self, db):
        from services.journal_layout import JournalLayoutBuilder
        from accounting_engine import AccountingError
        eng = JournalLayoutBuilder(db)
        source = {
            "partner_id": 1,
            "total_with_tax": Decimal("1130"),
            "inventory_cost_return": Decimal("1000"),
            "enable_vat_deduction": True,
            # 故意不给 tax_return
        }
        with pytest.raises(AccountingError) as exc:
            eng._build_purchase_return(source)
        assert "tax_return" in str(exc.value)


class TestDeclarationMapperRequired:
    """缺值必须抛 TRUTH_SOURCE_FIELD_MISSING，不能落到别的异常上。

    传真实的 result/profile：若校验被去掉，函数会继续算下去并产出结果（而不是抛错），
    用例才会红——传 None 的话任何异常都会被 pytest.raises(BusinessError) 接住，
    测不出「校验还在不在」。
    """

    def _result(self):
        from policy.policy_engine import VATResult
        return VATResult(
            total_revenue_l1=Decimal("100000"), tax_rate=Decimal("0.13"),
            tax_payable_gross=Decimal("13000"), tax_reduction=Decimal("0"),
            tax_payable=Decimal("3000"), reduction_item="一般纳税人",
            reduction_amount=Decimal("0"), ordinary_tax=Decimal("0"),
            special_tax_1pct=Decimal("0"), special_tax_3pct=Decimal("0"),
        )

    def _profile(self):
        from policy.entity_profile import EntityProfile
        return EntityProfile(vat_type="general", income_type="general",
                             surcharge_halved_l3=False,
                             effective_date=date(2026, 1, 1))

    def test_增值税映射缺进项报错(self):
        from policy.declaration_mapper import map_vat_to_main_form
        with pytest.raises(BusinessError) as exc:
            map_vat_to_main_form(self._result(), self._profile())
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING

    def test_增值税映射只缺留抵也报错(self):
        from policy.declaration_mapper import map_vat_to_main_form
        with pytest.raises(BusinessError) as exc:
            map_vat_to_main_form(self._result(), self._profile(),
                                 input_tax_l1=Decimal("1000"))
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING

    def test_增值税映射只缺进项也报错(self):
        """只缺进项、留抵正常：这条才真正测到 input_tax_l1 那道校验。

        两个都缺时，拆掉 input_tax_l1 校验会被 carry_forward_l1 拦住，
        测试仍绿——那样就测不出第一道校验还在不在。
        """
        from policy.declaration_mapper import map_vat_to_main_form
        with pytest.raises(BusinessError) as exc:
            map_vat_to_main_form(self._result(), self._profile(),
                                 carry_forward_l1=Decimal("0"))
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert "进项" in exc.value.message

    def test_所得税映射缺收入报错(self):
        from policy.declaration_mapper import map_income_tax_to_prepayment_form
        with pytest.raises(BusinessError) as exc:
            map_income_tax_to_prepayment_form(self._result(), self._profile())
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING


class TestVat2027GapExplicit:
    """2027 版映射里缺口字段不再用 or 0 兜底。"""

    def test_进项转出缺口仍算出正确应纳(self):
        from datetime import date as _date
        from policy.policy_engine import VATResult
        from policy.vat_declaration_2027 import DeclarationFacts, build_main_form

        result = VATResult(
            total_revenue_l1=Decimal("100000"), tax_rate=Decimal("0.13"),
            tax_payable_gross=Decimal("13000"), tax_reduction=Decimal("0"),
            tax_payable=Decimal("3000"), reduction_item="一般纳税人",
            reduction_amount=Decimal("0"), ordinary_tax=Decimal("0"),
            special_tax_1pct=Decimal("0"), special_tax_3pct=Decimal("0"),
        )
        facts = DeclarationFacts(
            total_revenue=Decimal("100000"), output_tax=Decimal("13000"),
            input_tax=Decimal("10000"), prior_carry_forward=Decimal("0"),
            # input_tax_transfer_out 不给 → 缺口
        )
        form = build_main_form(result, facts, period_start=_date(2027, 1, 1))
        # 缺口行不进 values
        assert "0B04" not in form["general"]["values"]
        gap_rows = {g["row"] for g in form["general"]["gaps"]}
        assert "0B04" in gap_rows
        # 公式仍按「无转出」算对
        assert form["general"]["values"]["0B05"] == 10000.0
