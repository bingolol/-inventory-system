"""User-visible labels for report warnings and source references.

Technical keys stay in API payloads; pages and generated text use these labels.
"""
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

SOURCE_TYPE_LABELS = {
    'account_move': '凭证',
    'bank_transaction': '银行流水',
    'cash_flow': '现金流水',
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
