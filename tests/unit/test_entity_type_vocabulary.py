"""EntityType 实体类型取值真相源闭合（审查 M12）。

G-32 护栏按 EntityType 成员值拦实体类型字段的散写取值；生产码里
related_entity_type / source_model / reverse_journal 第三参在用的每个
字符串都必须落在 EntityType 成员集内，否则护栏拦不到——取值真相源缺口。
本文件把新增成员的值与各使用点的闭合性钉死（值与历史字面量逐字相等，
老数据零迁移）。

两个命名空间：`tax_payable` 作为缴款实体的 related_entity_type 取值属实体类型
词汇（付款没有对应应付单据，按税种 + 属期定位申报快照）；作为资产负债表行字段键
时是报表字段词汇，命名真相源在 `reports/definitions/balance_sheet.py` 的
`TAX_PAYABLE_FIELD`，两处取值相等但不得互相引用。
"""
from operation_result import EntityType


def test_tax_payable_has_two_namespaces_with_equal_values():
    """缴款实体成员与报表行字段键取值逐字相等，换源不改历史数据与报表数值。"""
    from reports.definitions.balance_sheet import TAX_PAYABLE_FIELD

    assert TAX_PAYABLE_FIELD == EntityType.TAX_PAYABLE.value


def test_new_members_exact_values():
    """新增成员值必须与既有生产码历史字符串逐字相等。"""
    assert EntityType.FIXED_ASSET_DISPOSAL.value == "fixed_asset_disposal"
    assert EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value == "inventory_adjustment_approval"
    assert EntityType.INTANGIBLE_ASSET_DISPOSAL.value == "intangible_asset_disposal"
    assert EntityType.PERSONAL_ADVANCE_REPAY.value == "personal_advance_repay"
    assert EntityType.FIXED_ASSET_DEPRECIATION.value == "fixed_asset_depreciation"
    assert EntityType.INTANGIBLE_ASSET_AMORTIZATION.value == "intangible_asset_amortization"
    assert EntityType.TAX_PAYABLE.value == "tax_payable"
    # 商品期初入库的库存流水来源（R2b/P-2：此前是词汇表外字面量）
    assert EntityType.PRODUCT_OPENING.value == "product_opening"


def test_tax_payable_document_family_membership():
    """缴款实体入册后自动进来源引用词汇表（单据族由 EntityType 全成员派生）。"""
    from enums import SOURCE_REF_DOCUMENT_VALUES

    assert EntityType.TAX_PAYABLE.value in SOURCE_REF_DOCUMENT_VALUES


def test_known_other_sources_closed_over_entity_type():
    """营业外支出来源白名单（KNOWN_OTHER_SOURCES）必须全部在册。"""
    from crud.finance._non_operating import KNOWN_OTHER_SOURCES

    assert set(KNOWN_OTHER_SOURCES) <= {m.value for m in EntityType}


def test_asset_engine_source_models_closed_over_entity_type():
    """资产折旧/摊销凭证 source_model 类属性必须落在枚举成员集内。"""
    from engine_fixed_asset import FixedAssetEngine
    from engine_intangible_asset import IntangibleAssetEngine

    values = {m.value for m in EntityType}
    assert FixedAssetEngine.depreciation_source_model in values
    assert IntangibleAssetEngine.depreciation_source_model in values


def test_approval_source_model_closed_over_entity_type():
    """存货盘点审批凭证 source_model 常量（APPROVAL_SOURCE_MODEL）必须在册。"""
    from commands.product_commands import APPROVAL_SOURCE_MODEL

    assert APPROVAL_SOURCE_MODEL in {m.value for m in EntityType}
