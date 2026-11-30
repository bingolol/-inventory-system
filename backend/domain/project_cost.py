"""项目成本归集行的业务口径（#290）：无票硬件这条线的固定说明与判据。

无票硬件（`hardware_no_invoice`）是历史硬件支出：钱已经由个人垫付过账（借 4001 生产成本/
贷 2241 其他应付款），但没有发票、没有采购单，也没有存货数量账。因此它既走不了领用出库，
也不属于外包服务或人工，只能在项目成本里建立「项目 ↔ 已有垫付单」的关联。

这条线的金额与日期都是暂估口径，名称里的「一批」是金额汇总的暂称。说明文字必须随关联行与
结转批次一起保留，否则半年后没人能分清「一批」是 1 台还是 20 台、日期是发生日还是记账日。
判据与文案只在本模块定义一次，命令、台账与结转三处都引用这里。
"""

from __future__ import annotations

from enums import ProjectCostEntryType

# 关联与结转都要带上的固定说明：写清哪些事实待核、暂称不代表已核实数量。
PENDING_DETAILS_CAVEAT = (
    "无票硬件：设备名称、明细、数量、型号、供应商、发生日期及票据待核；"
    "名称中的「一批」等量词是金额汇总的暂称，不代表已核实设备台数；"
    "金额与日期均为暂估口径，取得明细或发票后按正式流程关联或更正"
)

# 台账与提示里的短标签（界面列名/标签用，不替代上面的完整说明）
PENDING_DETAILS_LABEL = "明细及票据待核"


def needs_pending_details(entry_type: str) -> bool:
    """该归集行类型是否属于「无票硬件、明细待核」这条线。"""
    return entry_type == ProjectCostEntryType.HARDWARE_NO_INVOICE


def pending_details_text(notes: str | None, entry_type: str) -> str:
    """归集行备注：无票硬件行的说明必须含暂称口径与待核范围，缺失项一并点名。

    调用方（界面或 AI）只要写了「交换机一批为暂称、日期暂估、明细及票据待核」这类内容就
    算合格；完全没写时由本函数补成标准说明，而不是让界面自己抄一份文案。
    """
    base = (notes or "").strip()
    if not needs_pending_details(entry_type):
        return base
    missing = _missing_caveat_parts(base)
    if not missing:
        return base
    return f"{base}；{PENDING_DETAILS_CAVEAT}" if base else PENDING_DETAILS_CAVEAT


def missing_pending_details(notes: str | None, entry_type: str) -> list[str]:
    """说明里缺了哪些必述要点（空列表表示合格）。命令层用它给出可执行的拒绝原因。"""
    if not needs_pending_details(entry_type):
        return []
    return _missing_caveat_parts((notes or "").strip())


# 必述要点的判据：每组只要命中任一同义词就算写了，避免逼着用户逐字抄同一句话。
_CAVEAT_GROUPS = (
    ("暂称口径", ("暂称", "暂名", "汇总口径", "金额汇总")),
    ("日期口径", ("暂估", "暂记", "估计")),
    ("明细待核", ("待核", "待确认", "待补", "未核实", "明细")),
)


def _missing_caveat_parts(notes: str) -> list[str]:
    return [label for label, words in _CAVEAT_GROUPS
            if not any(word in notes for word in words)]


def with_pending_details_caveat(notes: str | None, entry_types) -> str:
    """结转批次备注：只要批次里有无票硬件行，就把待核说明并进批次备注（不覆盖调用方原文）。

    结转凭证一过账，「未结转」状态就消失了；说明只留在归集行上时，结转台账与月结提示都会
    看不到它。所以说明必须跟着批次走，重复追加不再叠加同一句。
    """
    base = (notes or "").strip()
    if not any(needs_pending_details(entry_type) for entry_type in entry_types):
        return base
    if PENDING_DETAILS_CAVEAT in base:
        return base
    return f"{base}；{PENDING_DETAILS_CAVEAT}" if base else PENDING_DETAILS_CAVEAT
