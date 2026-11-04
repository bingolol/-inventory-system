"""User-visible labels for report warnings and source references.

Technical keys stay in API payloads; pages and generated text use these labels.
"""
from enums import SOURCE_REF_TYPE_LABELS

WARNING_CHECK_LABELS = {
    'cumulative_bridge': '累计衔接',
    'unallocated_profit_bridge': '未分配利润跨表',
    'opening_balance_check': '年初余额核对',
    'inventory_classification_missing': '存货分类',
    'expense_detail_classification_missing': '费用明细分类',
    'financial_classification_missing': '财务费用分类',
    'income_detail_classification_missing': '营业外明细分类',
    'cash_flow_unbalanced': '现金流不平',
    'cash_flow_classification_missing': '现金流分类',
    'balance_sheet_unbalanced': '资产负债表不平',
    'ledger_missing': '账簿缺失',
    'missing_depreciation': '折旧缺期',
    'suspicious_source': '疑似测试库存来源',
}

# 来源类型标签的唯一表在 enums.SOURCE_REF_TYPE_LABELS（两族同一入口，
# 界面经 /api/enums 取同一份），这里只做取值与中性兜底。


def warning_check_label(code: str) -> str:
    return WARNING_CHECK_LABELS.get(str(code or ''), '内部校验')


def source_type_label(code: str) -> str:
    return SOURCE_REF_TYPE_LABELS.get(str(code or ''), '来源')
