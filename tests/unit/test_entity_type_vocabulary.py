"""EntityType 实体类型取值真相源闭合（审查 M12）。

G-32 护栏按 EntityType 成员值拦实体类型字段的散写取值；生产码里
related_entity_type / source_model / reverse_journal 第三参在用的每个
字符串都必须落在 EntityType 成员集内，否则护栏拦不到——取值真相源缺口。
本文件把新增成员的值与各使用点的闭合性钉死（值与历史字面量逐字相等，
老数据零迁移）。

登记（2026-11-03）：related_entity_type 取值 "tax_payable"（cash_commands
缴税校验/changes 分支、mcp_server/tools.py 缴税默认值）暂不补成员——
G-32 值集合从 EntityType 全成员动态派生，"tax_payable" 一旦入册会把
balance_sheet/cwbb/report_rows 等报表行键词汇（另一命名空间）的 7 处
字面量新拦成违规；需先给 G-32 加报表键命名空间区分，另开票处理后再补。
"""
from operation_result import EntityType


def test_new_members_exact_values():
    """新增成员值必须与既有生产码历史字符串逐字相等。"""
    assert EntityType.FIXED_ASSET_DISPOSAL.value == "fixed_asset_disposal"
    assert EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value == "inventory_adjustment_approval"
    assert EntityType.INTANGIBLE_ASSET_DISPOSAL.value == "intangible_asset_disposal"
    assert EntityType.PERSONAL_ADVANCE_REPAY.value == "personal_advance_repay"
    assert EntityType.FIXED_ASSET_DEPRECIATION.value == "fixed_asset_depreciation"
    assert EntityType.INTANGIBLE_ASSET_AMORTIZATION.value == "intangible_asset_amortization"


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
