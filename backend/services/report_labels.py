"""User-visible labels for report warnings and source references.

Technical keys stay in API payloads; pages and generated text use these labels.
"""
from operation_result import EntityType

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

# 来源类型标签：只覆盖照填清单摘要实际会读到的取值（report_fill._source_summary）。
# 三份抄本（接口 Literal / 本表 / 前端本地映射）收敛到枚举唯一入口由票 #212 完成，
# 本轮只保证本表与 backend/source_ref.py 的词汇表不再叫两种名字。
SOURCE_TYPE_LABELS = {
    'account_move': '凭证',
    EntityType.BANK_ENTRY.value: '银行流水',
    EntityType.CASH_FLOW.value: '现金流水',
    'business_fact': '业务事实',
    'report_version': '报表版本',
    'report_evidence': '报表证据',
    'intake_fact': '资料事实',
    'tax_declaration': '申报快照',
    'user_statement': '用户说明',
    'rule': '规则',
}


def warning_check_label(code: str) -> str:
    return WARNING_CHECK_LABELS.get(str(code or ''), '内部校验')


def source_type_label(code: str) -> str:
    return SOURCE_TYPE_LABELS.get(str(code or ''), '来源')
