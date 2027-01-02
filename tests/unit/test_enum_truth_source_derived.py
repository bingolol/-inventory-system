"""#139 枚举真相源派生一致性：值序列、校验正则、MCP 工具 schema 与写入校验不得各抄一份。"""
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

import enums
from enums import (ALL_ENUMS, ASSET_CATEGORIES, CHANGE_TYPES_NEEDING_CHANGE_DATE,
                   EXPENSE_CATEGORIES, INTANGIBLE_ASSET_CATEGORIES,
                   INVOICE_CHANGE_TYPE_VALUES, INTAKE_EXCLUDED_EXPENSE_CATEGORIES,
                   InvoiceChangeType, RED_INVOICE_CHANGE_TYPES, VAT_FILING_TAXPAYER_TYPES)

REPO_ROOT = Path(__file__).resolve().parents[2]

VALUE_CASES = [
    (enums.ORDER_STATUS_VALUES, enums.OrderStatus),
    (enums.PAYMENT_STATUS_VALUES, enums.PaymentStatus),
    (enums.PAYMENT_METHOD_VALUES, enums.PaymentMethod),
    (enums.INVOICE_DIRECTION_VALUES, enums.InvoiceDirection),
    (enums.INVOICE_TYPE_VALUES, enums.InvoiceType),
    (enums.CERTIFICATION_STATUS_VALUES, enums.CertificationStatus),
    (enums.INVOICE_CHANGE_TYPE_VALUES, enums.InvoiceChangeType),
    (enums.INVOICE_REVIEW_STATUS_VALUES, enums.InvoiceReviewStatus),
    (enums.INVOICE_STATUS_VALUES, enums.InvoiceStatus),
    (enums.FLOW_CATEGORY_VALUES, enums.FlowCategory),
    (enums.TRANSACTION_TYPE_VALUES, enums.TransactionType),
    (enums.TAXPAYER_TYPE_VALUES, enums.TaxpayerType),
    (enums.ORDER_TYPE_VALUES, enums.OrderType),
    (enums.PERSONAL_ADVANCE_STATUS_VALUES, enums.PersonalAdvanceStatus),
    (enums.PROJECT_STATUS_VALUES, enums.ProjectStatus),
    (enums.PROJECT_COST_ENTRY_TYPE_VALUES, enums.ProjectCostEntryType),
]

PATTERN_CASES = [
    (enums.ORDER_STATUS_PATTERN, enums.ORDER_STATUS_VALUES),
    (enums.PAYMENT_STATUS_PATTERN, enums.PAYMENT_STATUS_VALUES),
    (enums.PAYMENT_METHOD_PATTERN, enums.PAYMENT_METHOD_VALUES),
    (enums.INVOICE_DIRECTION_PATTERN, enums.INVOICE_DIRECTION_VALUES),
    (enums.INVOICE_TYPE_PATTERN, enums.INVOICE_TYPE_VALUES),
    (enums.INVOICE_CHANGE_TYPE_PATTERN, enums.INVOICE_CHANGE_TYPE_VALUES),
    (enums.INVOICE_REVIEW_STATUS_PATTERN, enums.INVOICE_REVIEW_STATUS_VALUES),
    (enums.INVOICE_LINK_ORDER_TYPE_PATTERN, enums.INVOICE_LINK_ORDER_TYPE_VALUES),
    (enums.FLOW_CATEGORY_PATTERN, enums.FLOW_CATEGORY_VALUES),
    (enums.TRANSACTION_TYPE_PATTERN, enums.TRANSACTION_TYPE_VALUES),
    (enums.ASSET_STATUS_PATTERN, enums.ASSET_STATUS),
    (enums.DEPRECIATION_METHOD_PATTERN, enums.DEPRECIATION_METHODS),
    (enums.INTANGIBLE_ASSET_STATUS_PATTERN, enums.INTANGIBLE_ASSET_STATUS),
    # 集合由 ["income", EntityType.EXPENSE.value] 引用拼成，派生 pattern 才能挡住散写候选集
    (enums.PERSONAL_TRANSACTION_TYPE_PATTERN, enums.PERSONAL_TRANSACTION_TYPES),
    (enums.PROJECT_STATUS_PATTERN, enums.PROJECT_STATUS_VALUES),
    (enums.PROJECT_COST_ENTRY_TYPE_PATTERN, enums.PROJECT_COST_ENTRY_TYPE_VALUES),
]


@pytest.mark.parametrize("values, enum_cls", VALUE_CASES)
def test_derived_values_cover_every_class_member(values, enum_cls):
    members = {value for key, value in vars(enum_cls).items()
               if not key.startswith("_") and isinstance(value, str)}
    assert set(values) == members


@pytest.mark.parametrize("pattern, values", PATTERN_CASES)
def test_pattern_matches_every_value_and_nothing_else(pattern, values):
    compiled = re.compile(pattern)
    for value in values:
        assert compiled.match(value), (pattern, value)
    assert not compiled.match("not-a-valid-value")
    assert not compiled.match(values[0] + "后缀")


def test_legal_values_text_is_the_only_readable_render():
    """真相源 → 用户可读清单的唯一入口：顿号连接，不吐 Python 集合字面量（#144）。"""
    from errors import legal_values_text

    rendered = legal_values_text(enums.DEPRECIATION_METHODS)
    assert rendered == "年限平均法、双倍余额递减法、年数总和法"
    for marker in ("[", "]", "'", '"', "{", "}"):
        assert marker not in rendered


def test_change_type_subsets_derived_from_the_enum():
    assert set(RED_INVOICE_CHANGE_TYPES) | {InvoiceChangeType.NORMAL} == set(INVOICE_CHANGE_TYPE_VALUES)
    assert set(CHANGE_TYPES_NEEDING_CHANGE_DATE) < set(RED_INVOICE_CHANGE_TYPES)


def test_vat_filing_types_exclude_income_tax_only_status():
    """small_micro 是所得税优惠资格，不能作为增值税申报身份。"""
    assert set(VAT_FILING_TAXPAYER_TYPES) == {enums.TaxpayerType.SMALL_SCALE, enums.TaxpayerType.GENERAL}


def test_mcp_expense_category_enum_matches_truth_source():
    """MCP create_expense 曾只列 10/16 类别，导致合法类别在助手侧被拒。"""
    from mcp_server.tools import TOOL_TEMPLATES
    template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_expense")
    assert template["inputSchema"]["properties"]["category"]["enum"] == EXPENSE_CATEGORIES


def test_intangible_asset_status_is_validated_on_create_and_update():
    """INTANGIBLE_ASSET_STATUS_PATTERN 曾零引用，任意状态字串都能写库。"""
    from schemas.finance import IntangibleAssetCreate, IntangibleAssetUpdate
    base = dict(asset_code="WX1", name="软件", original_value=100, useful_life=12,
                start_date="2026-01-01", accumulated_amortization=0)
    with pytest.raises(ValidationError):
        IntangibleAssetCreate(**base, status="丢失")
    with pytest.raises(ValidationError):
        IntangibleAssetUpdate(status="丢失")
    assert IntangibleAssetCreate(**base, status="已报废").status == "已报废"
    assert IntangibleAssetUpdate(status=None).status is None


def test_asset_category_lists_reach_patterns_and_the_enum_endpoint():
    """#191 两类资产各自独立清单：清单→pattern→/api/enums 一条链。

    两清单仅在「其他」这个兜底类别上共用。
    """
    assert ALL_ENUMS["asset_categories"] == ASSET_CATEGORIES
    assert ALL_ENUMS["intangible_asset_categories"] == INTANGIBLE_ASSET_CATEGORIES
    # 两清单确实共用「其他」这一个兜底类别（实测），所以不能断言互斥；
    # 钉住当前交集内容，交集一旦扩大就红——这才是「各自独立清单」的可判据形态
    overlap = set(ASSET_CATEGORIES) & set(INTANGIBLE_ASSET_CATEGORIES)
    assert overlap == {"其他"}, f"两类资产类别清单的交集变了：{sorted(overlap)}"
    from schemas.finance import FixedAssetCreate, IntangibleAssetCreate

    fixed = dict(asset_code="FA-CAT-1", name="虚构类别设备", original_value=100,
                 salvage_rate=0, useful_life=12, start_date="2026-01-01",
                 depreciation_method="年限平均法", accumulated_depreciation=0,
                 status="在用", tax_rate=0, payment_method="company")
    with pytest.raises(ValidationError):
        FixedAssetCreate(**fixed, category="随手写的类别")
    assert FixedAssetCreate(**fixed, category="电子设备").category == "电子设备"
    # 空串 = 未填（界面下拉未选时的取值），不能判成非法值
    assert FixedAssetCreate(**fixed, category="").category is None

    intangible = dict(asset_code="IA-CAT-1", name="虚构类别软件", original_value=100,
                      useful_life=60, start_date="2026-01-01",
                      accumulated_amortization=0, status="使用中")
    with pytest.raises(ValidationError):
        IntangibleAssetCreate(**intangible, category="电子设备")
    assert IntangibleAssetCreate(**intangible, category="软件").category == "软件"


def test_legacy_asset_category_stays_readable_and_savable():
    """只紧不松（#191）：读取与更新侧不设 pattern，历史自由文本读得出、原样存得回。

    判据落在写入口（services/asset_category）：与存量相同放行、不同且清单外才拒。
    """
    from datetime import datetime

    import pytest

    from errors import BusinessError, ErrorCode
    from schemas.finance import FixedAssetOut, FixedAssetUpdate, IntangibleAssetUpdate
    from services.asset_category import (
        ensure_fixed_asset_category_change, ensure_intangible_asset_category_change,
    )

    legacy = "老板当年随手写的类别"
    assert FixedAssetUpdate(category=legacy).category == legacy
    assert IntangibleAssetUpdate(category=legacy).category == legacy
    asset = FixedAssetOut(
        id=1, account_id=1, asset_code="FA-CAT-1", name="历史设备", category=legacy,
        original_value=100, salvage_rate=0, useful_life=12, depreciation_method="年限平均法",
        start_date="2026-01-01", accumulated_depreciation=0, status="在用",
        created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1),
    )
    assert asset.category == legacy

    # 写入口三条判据：原样保存放行、清空放行、改成清单外的值拒绝
    ensure_fixed_asset_category_change(stored_category=legacy,
                                       incoming_category=legacy)
    ensure_intangible_asset_category_change(stored_category=legacy,
                                            incoming_category=legacy)
    with pytest.raises(BusinessError) as exc:
        ensure_fixed_asset_category_change(stored_category=legacy,
                                           incoming_category="另一个随手写的")
    assert exc.value.code is ErrorCode.ASSET_CATEGORY_INVALID


def test_mcp_fixed_asset_category_is_required_without_default():
    """MCP 建资产曾默认「电子设备」：改必填 + enum 取真相源，schema 里不留猜值。"""
    from mcp_server.tools import TOOL_TEMPLATES

    template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_fixed_asset")
    field = template["inputSchema"]["properties"]["category"]
    assert field["enum"] == ASSET_CATEGORIES
    assert "default" not in field
    assert "category" in template["inputSchema"]["required"]


def test_fixed_assets_page_takes_categories_from_the_enum_endpoint():
    source = (REPO_ROOT / "frontend/src/components/FixedAssetsTab.vue").read_text(encoding="utf-8")
    assert "assetCategoryOptions" in source
    # 硬编码检测针对「类别清单被静态抄写」的形状：类别值以字符串字面量出现才算。
    # 裸子串匹配是假阳性——「2241 其他应付款」这类会计科目文案含「其他」会被误伤
    # （该文案 2026-06 起就在页面里，判据一直红不正常）；真回归（option/数组抄写）
    # 必带引号，仍被本判据覆盖。
    hardcoded = [value for value in ASSET_CATEGORIES
                 if f'"{value}"' in source or f"'{value}'" in source or f"`{value}`" in source]
    assert not hardcoded, hardcoded


def test_order_status_fields_are_validated():
    from schemas.order import PurchaseOrderUpdate, SaleOrderUpdate
    for schema in (PurchaseOrderUpdate, SaleOrderUpdate):
        with pytest.raises(ValidationError):
            schema(status="refunded")
        with pytest.raises(ValidationError):
            schema(payment_status="refunded")
    with pytest.raises(ValidationError):
        PurchaseOrderUpdate(payment_method="cash")
    assert SaleOrderUpdate(status="cancelled", payment_status="paid").status == "cancelled"


def test_intake_expense_exclusions_shared_by_backend_and_frontend():
    """费用收件的类别排除表：后端拒绝 + 前端下拉过滤，两边必须同源。"""
    assert set(INTAKE_EXCLUDED_EXPENSE_CATEGORIES) < set(EXPENSE_CATEGORIES)
    assert ALL_ENUMS["intake_excluded_expense_categories"] == INTAKE_EXCLUDED_EXPENSE_CATEGORIES
    source = (REPO_ROOT / "frontend/src/components/IntakeBusiness.vue").read_text(encoding="utf-8")
    assert "intake_excluded_expense_categories" in source
    assert not [value for value in INTAKE_EXCLUDED_EXPENSE_CATEGORIES
                if value in source]


def test_original_invoice_correction_and_date_subsets_do_not_overlap():
    correction = enums.WHOLE_INVOICE_CORRECTION_CHANGE_TYPES
    date_required = enums.CHANGE_TYPES_NEEDING_CHANGE_DATE
    assert correction == (InvoiceChangeType.NORMAL, InvoiceChangeType.CORRECTION)
    assert date_required == (InvoiceChangeType.RETURN, InvoiceChangeType.ALLOWANCE)
    assert not set(correction) & set(date_required)
    assert set(correction) | set(date_required) == set(enums.INVOICE_CHANGE_TYPE_VALUES)


def test_vat_period_tax_types_are_not_all_payment_or_knowledge_tax_types():
    assert enums.VAT_PERIOD_DECLARATION_TAX_TYPES == (enums.PaymentTaxType.VAT, enums.PaymentTaxType.SURCHARGE)
    assert enums.DECLARATION_TAX_TYPE_VALUES == (*enums.VAT_PERIOD_DECLARATION_TAX_TYPES, enums.PaymentTaxType.INCOME_TAX)
    assert enums.PaymentTaxType.IIT not in enums.DECLARATION_TAX_TYPE_VALUES
    assert enums.KnowledgeTaxType.CIT not in enums.DECLARATION_TAX_TYPE_VALUES
    assert tuple(enums.ALL_ENUMS['declaration_tax_type']) == enums.DECLARATION_TAX_TYPE_VALUES
