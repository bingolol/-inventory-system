"""资产类别的写入校验（#191「只紧不松」）。

创建侧由 schema 的枚举 pattern 拦（合法值经 /api/enums 下发）；更新侧必须放行历史自由
文本——界面读出旧值再原样保存，不该被新校验拒掉。所以「与存量不同才判」的规则落在
已经拿到存量记录的位置，三个写入口共用这里。
"""
from enums import ASSET_CATEGORIES, INTANGIBLE_ASSET_CATEGORIES
from errors import BusinessError, ErrorCode, legal_values_text

_FIXED_ASSET_KIND_LABEL = "固定资产"
_INTANGIBLE_ASSET_KIND_LABEL = "无形资产"


def _ensure_category_changed(*, stored_category, incoming_category, legal_values, asset_kind_label):
    # 留空表示「未填/清空」，与存量相同表示原样保存历史自由文本 —— 两种都不算新写非法值
    if not (incoming_category or "").strip() or incoming_category == stored_category:
        return
    if incoming_category in legal_values:
        return
    raise BusinessError(
        code=ErrorCode.ASSET_CATEGORY_INVALID,
        action_data={"options": list(legal_values)},
        data={
            "category": incoming_category,
            "asset_kind_label": asset_kind_label,
            "valid_values_text": legal_values_text(legal_values),
        },
    )


def ensure_fixed_asset_category_change(*, stored_category, incoming_category) -> None:
    """固定资产类别改动：旧值原样保存放行，改成清单外的值拒绝。"""
    _ensure_category_changed(stored_category=stored_category, incoming_category=incoming_category,
                             legal_values=ASSET_CATEGORIES,
                             asset_kind_label=_FIXED_ASSET_KIND_LABEL)


def ensure_intangible_asset_category_change(*, stored_category, incoming_category) -> None:
    """无形资产类别改动：清单独立于固定资产，其余同口径。"""
    _ensure_category_changed(stored_category=stored_category, incoming_category=incoming_category,
                             legal_values=INTANGIBLE_ASSET_CATEGORIES,
                             asset_kind_label=_INTANGIBLE_ASSET_KIND_LABEL)
