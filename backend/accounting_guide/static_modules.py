"""会计教育指引 — 纯静态数据模块
模块 5（月末结账）、6（费用分类）、7（库存成本）、8（红冲/冲销）
零依赖，可独立测试。
"""
from account_codes import ADMINISTRATIVE_EXPENSES, FINANCIAL_EXPENSES, INCOME_TAX_EXPENSE, SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE


def build_module_month_close():
    return {
        "steps": [
            {
                "order": 1, "title": "计提固定资产折旧",
                "icon": "build",
                "what": "机器设备、办公设备等固定资产每年都有损耗，每个月要把这笔损耗计提为费用。",
                "why": "如果不计提折旧，资产虚高、费用虚低、利润虚增，多交了所得税你都不知道。",
                "how": "系统根据每项固定资产的折旧方法（默认年限平均法）自动计算当月折旧额。\n借：管理费用/销售费用（折旧额）\n贷：累计折旧（折旧额）",
                "trigger": "月结接口 POST /api/finance/month-close 自动触发", "br": "BR-12"
            },
            {
                "order": 2, "title": "计算当期增值税", "icon": "calc",
                "what": "汇总本期的销项发票（卖货开出去的）和进项发票（进货收回来的），算出应缴增值税。",
                "why": "小规模按核定月/季申报、一般纳税人按月申报，必须知道本期该缴多少才能及时申报，避免滞纳金。",
                "how": "小规模：按核定周期销售额判断起征点（月10万/季30万；2026 年起未达到免征、达到全额计税；2023—2025 年不超过且含本数免征），普票免征；专票按交易选择 1% 或 3%\n一般纳税人：销项税额 - 进项税额 - 上期留抵 = 应缴税额\n（详见模块 2 增值税说明）",
                "trigger": "月结自动汇总发票数据", "br": "BR-14"
            },
            {
                "order": 3, "title": "计提附加税", "icon": "plus",
                "what": "以应缴增值税为基数，计提城建税（按账本城建税档次：市区 7%、县城/镇 5%、其他 1%）、教育费附加（3%）、地方教育附加（2%）。",
                "why": "附加税跟着增值税走，增值税算出来了就必须计提附加税。",
                "how": "应缴增值税 × (城建税档次税率 + 3% + 2%) × 减半系数\n小规模/小微/个体户享受六税两费减半（市区档实际 6%，县城/镇档 5%，其他档 3%）\n档次在建账时选择、可在账本设置中修改\n（详见模块 4 附加税说明）",
                "trigger": "月结在算完增值税后自动计提", "br": "BR-11"
            },
            {
                "order": 4, "title": "结转未交增值税（仅一般纳税人）", "icon": "transfer",
                "what": "把\"应交增值税\"科目的余额转入\"未交增值税\"科目，清晰区分当期和往期。",
                "why": "会计惯例：每月末清空当期应交增值税科目，结转到未交增值税科目，方便下月重新计算。",
                "how": "借：应交税费-转出未交增值税（222106）\n贷：应交税费-未交增值税（222107）\n小规模纳税人不需要这一步",
                "trigger": "仅一般纳税人月结时自动执行", "br": "BR-11"
            },
            {
                "order": 5, "title": "计算并计提企业所得税", "icon": "tax",
                "what": "汇总本月收入减去本月成本减去本月费用，算出利润，然后按税率计提企业所得税。",
                "why": "所得税是季度预缴年终汇算，每个季度末必须计提，不然报表上的净利润不准。",
                "how": "利润总额 × 适用税率（5% 或 25%）\n亏损不缴税，个体户不缴企业所得税\n（详见模块 3 企业所得税说明）",
                "trigger": "月结在以上 4 步都完成后自动计算", "br": "BR-15, BR-16"
            },
        ],
        "note": "月结是一个整体流程，前一步没做完不能跳到下一步。月结完成后会自动生成利润表和资产负债表，用于核对数据是否正确。",
        "tax_calendar": [
            {"period": "每月1-15日", "task": "增值税月度申报（一般纳税人必须，小规模可选查看）", "deadline": "15日", "urgent": True},
            {"period": "每月月底", "task": "月末结账：确保本月全部业务已录入，执行系统月结操作（自动计提折旧、计算增值税、计提附加税）", "deadline": "月末最后一天", "urgent": True},
            {"period": "每月", "task": "核对银行流水，确保账面余额与银行实际余额一致", "deadline": "建议每周一次", "urgent": False},
            {"period": "每月", "task": "工资计提与发放：通过费用支出模块记录工资费用", "deadline": "工资发放日", "urgent": False},
            {"period": "每月月底", "task": "存货盘点核对：系统库存数 vs 实际仓库数，有差异及时做盘点调整", "deadline": "月末", "urgent": False},
            {"period": "每月20日后", "task": "检查发票余量：确保有足够发票应对月底开票需求", "deadline": "月底前", "urgent": False},
            {"period": "1/4/7/10月 1-15日", "task": "季度申报期：增值税季度申报 + 企业所得税季度预缴", "deadline": "15日", "urgent": True},
            {"period": "3/6/9/12月 月底", "task": "季度末：必须执行月结，计提企业所得税（季度预缴依据）", "deadline": "季度末最后一天", "urgent": True},
            {"period": "1月1日-5月31日", "task": "年度汇算清缴期：完成上一年度企业所得税年度申报", "deadline": "5月31日", "urgent": True},
            {"period": "1月1日-6月30日", "task": "工商年报：通过国家企业信用信息公示系统报送上年度工商年报。逾期将被列入经营异常名录", "deadline": "6月30日", "urgent": True},
            {"period": "7-9月", "task": "残疾人就业保障金申报（各地时间略有不同，以当地残联通知为准）", "deadline": "以当地通知为准", "urgent": False},
            {"period": "10-12月", "task": "提前准备年度结账：清理暂估入库、核对应收应付余额、盘点固定资产、确认全年费用完整性", "deadline": "12月31日", "urgent": False},
            {"period": "12月31日前", "task": "年度结账：确保全年账务完整，生成年度报表，为汇算清缴做准备", "deadline": "12月31日", "urgent": True},
            {"period": "次年1-3月", "task": "会计档案年度归档：凭证、账簿、报表、发票存根、银行对账单等整理归档", "deadline": "次年3月31日", "urgent": False},
            {"period": "持续", "task": "催收90天以上应收账款，避免坏账风险", "deadline": "持续", "urgent": False},
            {"period": "持续", "task": "关注连续12个月累计销售额：小规模纳税人超过500万将被强制认定为一般纳税人（不可逆）", "deadline": "持续关注", "urgent": False},
        ],
    }


def build_module_expenses():
    categories = [
        {"code": ADMINISTRATIVE_EXPENSES, "name": "管理费用",
         "what": "公司日常运营的开销，和产品生产/销售不直接相关的支出。",
         "examples": ["房租", "水电费", "办公用品", "员工工资", "物业费", "差旅费", "快递费", "电话费/网费", "维修费"],
         "tip": "这是最常见的费用类型，大部分日常支出都属于管理费用"},
        {"code": SELLING_EXPENSES, "name": "销售费用",
         "what": "为了把产品卖出去而花的钱，和销售直接相关的支出。",
         "examples": ["广告宣传费", "运输/物流费", "包装费", "业务招待费", "销售佣金"],
         "tip": "如果是为了推广产品、送货产生的费用，归到这里"},
        {"code": FINANCIAL_EXPENSES, "name": "财务费用",
         "what": "和钱本身相关的支出，不是买东西花出去，而是资金占用/周转产生的成本。",
         "examples": ["银行转账手续费", "贷款利息", "汇兑损失", "现金折扣"],
         "tip": "银行卡转账时扣的那几块钱手续费就属于财务费用"},
        {"code": TAXES_AND_SURCHARGES_EXPENSE, "name": "税金及附加",
         "what": "企业经营过程中产生的税费（但不包括增值税和企业所得税）。",
         "examples": ["城建税", "教育费附加", "地方教育附加", "印花税", "房产税"],
         "tip": "增值税不允许列入费用！增值税是你替税务局代收的负债，不是费用"},
        {"code": INCOME_TAX_EXPENSE, "name": "所得税费用",
         "what": "公司有利润就要交企业所得税，这笔税本身就是一项费用。",
         "examples": ["企业所得税（按季度计提）"],
         "tip": "注意：增值税不是费用，但企业所得税是费用！两者性质完全不同"},
    ]
    return {
        "categories": categories,
        "common_mistakes": [
            {"mistake": "把增值税当成费用",
             "correct": "增值税是「负债」，你收客户的钱是替税务局收的，不是你的费用。交增值税不会减少你的利润。"},
            {"mistake": "把进货款当成费用",
             "correct": "进货花的钱是「营业成本」，不是费用。成本是生产/采购商品的支出，费用是运营公司的开销。两者在利润表上分开列示。"},
            {"mistake": "把购买固定资产的钱一次性当费用",
             "correct": "买电脑/机器/车等固定资产，不能一次性记费用。要通过「折旧」分期摊入费用。否则当月利润会严重失真。"},
        ],
    }


def build_module_cogs():
    return {
        "method": "移动加权平均法",
        "method_explain": "每次进货后都重新计算库存均价：新均价 = (旧库存金额 + 新进货金额) / (旧库存数量 + 新进货数量)",
        "example": {
            "before": {"qty": 10, "unit_price": 5.00, "total": 50.00,
                       "desc": "月初库存：10 个零件，进价 5 元/个"},
            "purchase": {"qty": 5, "unit_price": 7.00, "total": 35.00,
                         "desc": "月中又进货：5 个零件，这次进价涨到 7 元/个"},
            "calc": "(50 + 35) / (10 + 5) = 85 / 15 = 5.67 元/个",
            "after": {"qty": 15, "unit_price": 5.67, "total": 85.00,
                      "desc": "新的加权平均成本：5.67 元/个"},
        },
        "sale_principle": "卖货时，系统自动按当前加权平均价锁定成本到 SaleItem.unit_cost。这个价格一旦记下就不能再改（BR-7）。",
        "rules": [
            "库存的唯一真相源是 StockMove 流水表，不是 Inventory 汇总表",
            "出库成本取 SaleItem.unit_cost，禁止读 Product.purchase_price 算成本",
            "StockMove 一旦生成严禁修改或删除，错误必须通过红冲修正",
            "创建商品时不能设初始库存，库存必须通过采购单/期初余额/盘点调整单入库",
        ],
    }


def build_module_reversal():
    return {
        "principle": "审计要求：所有操作必须留痕迹。直接删除记录，税务局查账就有口说不清。所以系统用「红冲/反向分录」代替删除。",
        "analogy": "就像用铅笔写字，写错了不能拿橡皮擦，只能在旁边再用红笔写一行负的，正负相抵 = 0，但两笔记录都在。",
        "types": [
            {"name": "发票红冲", "route": "POST /api/invoices/{id}/reverse",
             "what": "开错发票了 → 标记原发票作废 → 生成一张红字发票（负数金额）→ 如有对应的采购/销售单，自动回退库存。红字发票号码前缀 H-",
             "path": "原号 SP2026-001 → 红字 H-SP2026-001", "br": "BR-18"},
            {"name": "费用冲红", "route": "POST /api/expenses/{id}/reverse",
             "what": "费用记错了 → 标记原费用作废 → 生成与原分录金额相反的新分录（借:银行存款, 贷:费用）", "br": "BR-19"},
            {"name": "采购/销售取消", "route": "POST /api/purchases/{id}/cancel",
             "what": "订单下错了 → 标记取消 → 生成反向库存移动（库存退回）→ 冲红总账凭证", "br": "BR-19"},
            {"name": "收款/付款冲销", "route": "订单批量冲销：orders/_cash_cancel 的 reverse_receipts / reverse_payments",
             "what": "收付款记错了 → 生成反向 BankTransaction → 回滚银行余额 → 还原订单 payment_status", "br": "BR-6"},
        ],
        "immutable_tables": [
            {"table": "StockMove", "desc": "库存流水 — ORM + DB 双层拦截 UPDATE"},
            {"table": "AccountMove", "desc": "会计凭证 — ORM + DB 双层拦截 UPDATE"},
            {"table": "FixedAssetDepreciation", "desc": "折旧流水 — ORM + DB 双层拦截 UPDATE"},
            {"table": "SaleItem.unit_cost", "desc": "销售成本 — @property 只读保护"},
        ],
        "br_ref": "BR-6, BR-8, BR-18, BR-19",
    }
