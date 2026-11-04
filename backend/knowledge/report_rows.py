"""会小企01/02/03表实际输出行与取数键映射。

field_keys 是 DSL Field；template_keys 是模板直接读取、但不在 DSL 定义里的
利润表明细键（如 resource_tax、interest_net_expense）。
两者都为空 = 模板行当前没有取数来源，建显式 gap。
"""
from reports.definitions.balance_sheet import TAX_PAYABLE_FIELD

TEMPLATE_EXTRA_KEYS = {
    ('income_statement', 7): ('resource_tax',),
    ('income_statement', 8): ('land_appreciation_tax',),
    ('income_statement', 9): ('property_tax', 'land_use_tax', 'vehicle_vessel_tax',
                              'stamp_tax'),
    ('income_statement', 10): ('environmental_tax',),
    ('income_statement', 12): ('goods_repair',),
    ('income_statement', 13): ('advertising',),
    ('income_statement', 15): ('startup',),
    ('income_statement', 16): ('entertainment',),
    ('income_statement', 17): ('research',),
    ('income_statement', 19): ('interest_net_expense',),
}

TEMPLATE_REPORT_ROWS = {
    'balance_sheet': [
        (1, '货币资金', ('monetary_funds',)),
        (2, '短期投资', ()),
        (3, '应收票据', ()),
        (4, '应收账款', ('accounts_receivable',)),
        (5, '预付账款', ('prepayments',)),
        (6, '应收股利', ()),
        (7, '应收利息', ()),
        (8, '其他应收款', ('other_receivable',)),
        (9, '存货', ('inventory',)),
        (10, '其中：原材料', ('raw_materials',)),
        (11, '在产品', ('work_in_progress',)),
        (12, '库存商品', ('inventory_goods',)),
        (13, '周转材料', ('turnover_materials',)),
        (14, '其他流动资产', ('prepaid_tax', '_income_tax_overpaid', 'deferred_assets')),
        (15, '流动资产合计', ('total_current_assets',)),
        (16, '长期债券投资', ()),
        (17, '长期股权投资', ()),
        (18, '固定资产原价', ('fixed_assets_original',)),
        (19, '减：累计折旧', ('accumulated_depreciation',)),
        (20, '固定资产账面价值', ('fixed_assets_net',)),
        (21, '在建工程', ()),
        (22, '工程物资', ()),
        (23, '固定资产清理', ()),
        (24, '生产性生物资产', ()),
        (25, '无形资产', ('intangible_assets_net',)),
        (26, '开发支出', ()),
        (27, '长期待摊费用', ()),
        (28, '其他非流动资产', ()),
        (29, '非流动资产合计', ('total_non_current_assets',)),
        (30, '资产合计', ('total_assets',)),
        (31, '短期借款', ('short_term_borrowings',)),
        (32, '应付票据', ()),
        (33, '应付账款', ('accounts_payable',)),
        (34, '预收账款', ('advance_receipts',)),
        (35, '应付职工薪酬', ('salaries_payable',)),
        (36, '应交税费', (TAX_PAYABLE_FIELD,)),
        (37, '应付利息', ()),
        (38, '应付利润', ()),
        (39, '其他应付款', ('other_payable',)),
        (40, '其他流动负债', ()),
        (41, '流动负债合计', ('total_current_liabilities',)),
        (42, '长期借款', ('long_term_borrowings',)),
        (43, '长期应付款', ()),
        (44, '递延收益', ()),
        (45, '其他非流动负债', ()),
        (46, '非流动负债合计', ('total_non_current_liabilities',)),
        (47, '负债合计', ('total_liabilities',)),
        (48, '实收资本（或股本）', ('paid_in_capital',)),
        (49, '资本公积', ('capital_reserve',)),
        (50, '盈余公积', ('surplus_reserve',)),
        (51, '未分配利润', ('retained_earnings', 'period_profit')),
        (52, '所有者权益（或股东权益）合计', ('total_equity',)),
        (53, '负债和所有者权益（或股东权益）总计', ('total_liabilities_and_equity',)),
    ],
    'income_statement': [
        (1, '一、营业收入', ('revenue',)),
        (2, '减：营业成本', ('cost_of_goods_sold',)),
        (3, '税金及附加', ('tax_surcharges',)),
        (4, '其中：消费税', ('consumption_tax',)),
        (5, '营业税', ()),
        (6, '城市维护建设税', ('urban_construction_tax_l1',)),
        (7, '资源税', ()),
        (8, '土地增值税', ()),
        (9, '城镇土地使用税、房产税、车船税、印花税', ()),
        (10, '教育费附加、矿产资源补偿费、排污费',
         ('education_surcharge_l1', 'local_education_surcharge_l1')),
        (11, '销售费用', ('selling_expenses',)),
        (12, '其中：商品维修费', ()),
        (13, '广告费和业务宣传费', ()),
        (14, '管理费用', ('administrative_expenses',)),
        (15, '其中：开办费', ()),
        (16, '业务招待费', ()),
        (17, '研究费用', ()),
        (18, '财务费用', ('financial_expenses',)),
        (19, '其中：利息费用（收入以“-”号填列）', ()),
        (20, '加：投资收益（损失以“-”号填列）', ()),
        (21, '二、营业利润（亏损以“-”号填列）', ('operating_profit',)),
        (22, '加：营业外收入', ('non_operating_income',)),
        (23, '其中：政府补助', ()),
        (24, '减：营业外支出', ('non_operating_expense',)),
        (25, '其中：坏账损失', ()),
        (26, '无法收回的长期债券投资损失', ()),
        (27, '无法收回的长期股权投资损失', ()),
        (28, '自然灾害等不可抗力因素造成的损失', ()),
        (29, '税收滞纳金', ('tax_late_fee',)),
        (30, '三、利润总额（亏损总额以“-”号填列）', ('gross_profit_total',)),
        (31, '减：所得税费用', ('income_tax_expense',)),
        (32, '四、净利润（净亏损以“-”号填列）', ('net_profit',)),
    ],
    'cash_flow_statement': [
        (1, '销售产成品、商品、提供劳务收到的现金', ('CF01',)),
        (2, '收到其他与经营活动有关的现金', ('CF02',)),
        (3, '购买原材料、商品、接受劳务支付的现金', ('CF03',)),
        (4, '支付的职工薪酬', ('CF04',)),
        (5, '支付的税费', ('CF05',)),
        (6, '支付其他与经营活动有关的现金', ('CF06',)),
        (7, '经营活动产生的现金流量净额', ('net_operating',)),
        (8, '收回短期投资、长期债券投资和长期股权投资收到的现金', ('CF08',)),
        (9, '取得投资收益收到的现金', ('CF09',)),
        (10, '处置固定资产、无形资产和其他非流动资产收回的现金净额', ('CF10',)),
        (11, '短期投资、长期债券投资和长期股权投资支付的现金', ('CF11',)),
        (12, '购建固定资产、无形资产和其他非流动资产支付的现金', ('CF12',)),
        (13, '投资活动产生的现金流量净额', ('net_investing',)),
        (14, '取得借款收到的现金', ('CF14',)),
        (15, '吸收投资者投资收到的现金', ('CF15',)),
        (16, '偿还借款本金支付的现金', ('CF16',)),
        (17, '偿还借款利息支付的现金', ('CF17',)),
        (18, '分配利润支付的现金', ('CF18',)),
        (19, '筹资活动产生的现金流量净额', ('net_financing',)),
        (20, '四、现金净增加额', ('net_cash_flow',)),
        (21, '加：期初现金余额', ('beginning_cash',)),
        (22, '五、期末现金余额', ('ending_cash',)),
    ],
}


def data_keys(report_type, line_no, field_keys):
    """一行的全部取数键：DSL Field + 模板直读键。"""
    return tuple(field_keys) + tuple(TEMPLATE_EXTRA_KEYS.get((report_type, line_no), ()))


ROW_KEYS_INDEX = {
    (report_type, line_no): data_keys(report_type, line_no, keys)
    for report_type, rows in TEMPLATE_REPORT_ROWS.items()
    for line_no, _name, keys in rows
}


def row_data_keys(report_type, line_no):
    """一行的全部取数键；行次表没有该行时返回空。

    行次分派统一从这里派生：任何模块都不再自写「行次 → 取数键」映射，
    行次表调整后分派与取数自动跟随。
    """
    return ROW_KEYS_INDEX.get((report_type, line_no), ())
