"""小企业会计准则财务报表（会小企01/02/03表）模板对接

将现有 generate_balance_sheet / generate_income_statement / generate_cash_flow_statement
的输出映射到税务申报模板行次，供前端展示和 .xls 导出使用。
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from sqlalchemy.orm import Session

from utils import _d, Q2, end_of_day
from utils.period import quarter_end_date, quarter_of_date, quarter_start_date
from reports.engine import ReportEngine
from reports.definitions.balance_sheet import BALANCE_SHEET, TAX_PAYABLE_FIELD
from ._snapshot import LedgerSnapshot
from .income_statement import generate_income_statement
from .cash_flow import generate_cash_flow_statement
from schemas.financial_report import parse_report_selection
from services.report_identity import report_fingerprint
from account_codes import ADMINISTRATIVE_EXPENSES, APPENDIX_UNSEEDED_CODES, INVENTORY_GOODS, PRODUCTION_COST, RAW_MATERIALS, SELLING_EXPENSES
from operation_result import EntityType


ReportType = Literal["monthly", "quarterly", "annual"]


def _last_day_of_month(d: datetime) -> datetime:
    if d.month == 12:
        return d.replace(year=d.year + 1, month=1, day=1) - timedelta(days=1)
    return d.replace(month=d.month + 1, day=1) - timedelta(days=1)


def _quarter_start_end(d: datetime):
    """所在季度的起止；沿用入参时间分量，与原实现逐值一致。"""
    quarter = quarter_of_date(d)
    start = d.replace(month=quarter_start_date(d.year, quarter).month, day=1)
    end_date = quarter_end_date(d.year, quarter)
    return start, d.replace(month=end_date.month, day=end_date.day)


def _derive_periods(report_type: ReportType, date_str: str):
    d = datetime.strptime(date_str, "%Y-%m-%d")
    year_start = d.replace(month=1, day=1)
    year_end = d.replace(month=12, day=31)
    prior_year_start = year_start.replace(year=d.year - 1)
    prior_year_end = year_end.replace(year=d.year - 1)

    if report_type == "monthly":
        period_start = d.replace(day=1)
        period_end = _last_day_of_month(d)
    elif report_type == "quarterly":
        period_start, period_end = _quarter_start_end(d)
    else:  # annual
        period_start = year_start
        period_end = year_end

    return {
        "period_start": period_start.strftime("%Y-%m-%d"),
        "period_end": period_end.strftime("%Y-%m-%d"),
        "year_start": year_start.strftime("%Y-%m-%d"),
        "year_end": year_end.strftime("%Y-%m-%d"),
        "prior_year_start": prior_year_start.strftime("%Y-%m-%d"),
        "prior_year_end": prior_year_end.strftime("%Y-%m-%d"),
    }


def _fmt(v) -> float:
    return float(_d(v).quantize(Q2))


def generate_cwbb_xqykjzz(
    db: Session,
    account_id: int,
    report_type: ReportType,
    date: str,
    account,
):
    """生成小企业会计准则财务报表（月季报/年报）模板数据

    Args:
        db: 数据库会话
        account_id: 账本ID
        report_type: monthly / quarterly / annual
        date: 报表日期（资产负债表期末日期，同时也是利润表/现金流量表期间终点）
        account: Account ORM 对象，用于读取纳税人信息
    """
    selection = parse_report_selection({'report_type': report_type, 'date': date})
    periods = _derive_periods(selection.report_type, selection.date.isoformat())
    end_date = periods["period_end"]
    start_date = periods["period_start"]
    year_start = periods["year_start"]
    prior_start = periods["prior_year_start"]
    prior_end = periods["prior_year_end"]

    # 期末资产负债表（DSL 报表引擎）
    end_dt = end_of_day(datetime.strptime(end_date, "%Y-%m-%d"))
    engine = ReportEngine()
    sn_end = LedgerSnapshot(db, account_id, bs_cutoff=end_dt)
    opening_dt = datetime.strptime(year_start, '%Y-%m-%d')
    sn_start = LedgerSnapshot(db, account_id, bs_cutoff=opening_dt, opening_at=opening_dt)
    bs_end_trace = engine.execute(BALANCE_SHEET, sn_end, trace=True)
    bs_start_trace = engine.execute(BALANCE_SHEET, sn_start, trace=True)
    bs_end = {key: entry['value'] for key, entry in bs_end_trace.items()}
    bs_start = {key: entry['value'] for key, entry in bs_start_trace.items()}
    issues = []

    # 旧期初只有存货总额，1405是历史入账默认，不能据此声称用户已确认都是商品。
    inventory_gaps = {}
    for label, snapshot, values in [('期末', sn_end, bs_end), ('年初', sn_start, bs_start)]:
        classified = Decimal('0')
        for key, code in [('raw_materials', RAW_MATERIALS), ('inventory_goods', INVENTORY_GOODS), ('work_in_progress', PRODUCTION_COST), ('turnover_materials', APPENDIX_UNSEEDED_CODES['周转材料'])]:
            d, c = snapshot.per_dc(code, datetime.min, snapshot.cutoff, exclude=frozenset({EntityType.OPENING_BALANCE.value}))
            values[key] = d - c
            classified += d - c
        # @verifies: 资产负债表存货总额 对 材料/商品/在制/周转材料四类之和。
        # 差值是「尚缺分类依据」的缺口读数，不派生新金额；合进引擎就变成自证，故留在读侧。
        gap = (_d(values['inventory']) - classified).quantize(Q2)
        inventory_gaps[label] = gap
        if gap:
            issues.append({'code': 'inventory_classification_missing', 'item': label + '存货分类',
                'amount': str(gap), 'message': f'{label}存货有{gap}元尚缺材料/商品分类依据，请核对期初或原业务，不按名称猜分拆'})

    # 利润表
    is_period = generate_income_statement(db, account_id, start_date, end_date)
    is_cumulative = generate_income_statement(db, account_id, year_start, end_date)
    is_prior = generate_income_statement(db, account_id, prior_start, prior_end)

    # 现金流量表
    cf_period = generate_cash_flow_statement(db, account_id, start_date, end_date)
    cf_cumulative = generate_cash_flow_statement(db, account_id, year_start, end_date)
    cf_prior = generate_cash_flow_statement(db, account_id, prior_start, prior_end)

    def bs_item(line_no: int, name: str, end_key: str, start_key: str):
        def amount(data, key):
            value = sum((_d(data.get(k, 0)) for k in key), Decimal('0')) if isinstance(key, (list, tuple)) else _d(data.get(key, 0))
            return abs(value) if line_no == 19 else value
        def sources(trace, key):
            keys = key if isinstance(key, (tuple, list)) else [key]
            entries = [entry for field in keys for entry in trace.get(field, {}).get('contributions', [])
                       if line_no not in (10, 11, 12, 13) or entry.get('source_model') != EntityType.OPENING_BALANCE.value]
            return [entry for index, entry in enumerate(entries) if entry not in entries[:index]]
        return {
            "line_no": line_no,
            "name": name,
            "end_amount": _fmt(amount(bs_end, end_key)),
            "start_amount": _fmt(amount(bs_start, start_key)),
            'end_sources': sources(bs_end_trace, end_key),
            'start_sources': sources(bs_start_trace, start_key),
        }

    def is_item(line_no: int, name: str, period_key, cumulative_key, prior_key):
        """period_key/cumulative_key/prior_key 可为单 key 或 key 列表（多列求和）"""
        def _get(data, key):
            if isinstance(key, (list, tuple)):
                return sum(_d(data.get(k, 0)) for k in key)
            if key in data.get('expense_details', {}).get('amounts', {}):
                return data['expense_details']['amounts'][key]
            return _d(data.get(key, 0))
        return {
            "line_no": line_no,
            "name": name,
            "period_amount": _fmt(_get(is_period, period_key)),
            "cumulative_amount": _fmt(_get(is_cumulative, cumulative_key)),
            "prior_amount": _fmt(_get(is_prior, prior_key)),
        }

    def cf_item(line_no: int, name: str, period_key, cumulative_key, prior_key):
        """period_key/cumulative_key/prior_key 可为单 key 或 key 列表；
        tuple 表示嵌套访问如 ("operating_activities", "net")；
        key 以 'CF' 开头时从 cf_details 取数（正常流出项目变号，退款保留相反方向），
        否则从现金流表顶层取数（带符号）。"""
        def _get(data, key):
            if isinstance(key, list):
                # 列表表示多个独立 key 求和
                return sum(_get(data, k) for k in key)
            if isinstance(key, tuple):
                # 元组表示嵌套字典访问
                first, rest = key[0], key[1:]
                return _get(data.get(first, {}), rest[0] if len(rest) == 1 else rest)
            if isinstance(key, str) and key.startswith("CF"):
                amount = _d(data.get("cf_details", {}).get(key, 0))
                return -amount if key in {'CF03', 'CF04', 'CF05', 'CF06', 'CF11', 'CF12', 'CF16', 'CF17', 'CF18'} else amount
            return _d(data.get(key, 0))
        return {
            "line_no": line_no,
            "name": name,
            "period_amount": _fmt(_get(cf_period, period_key)),
            "cumulative_amount": _fmt(_get(cf_cumulative, cumulative_key)),
            "prior_amount": _fmt(_get(cf_prior, prior_key)),
        }

    # 资产负债表（会小企01表）
    balance_sheet = [
        bs_item(1, "货币资金", "monetary_funds", "monetary_funds"),
        bs_item(2, "短期投资", None, None),
        bs_item(3, "应收票据", None, None),
        bs_item(4, "应收账款", "accounts_receivable", "accounts_receivable"),
        bs_item(5, "预付账款", "prepayments", "prepayments"),
        bs_item(6, "应收股利", None, None),
        bs_item(7, "应收利息", None, None),
        bs_item(8, "其他应收款", "other_receivable", "other_receivable"),
        bs_item(9, "存货", "inventory", "inventory"),
        bs_item(10, "其中：原材料", "raw_materials", "raw_materials"),
        bs_item(11, "在产品", "work_in_progress", "work_in_progress"),
        bs_item(12, "库存商品", "inventory_goods", "inventory_goods"),
        bs_item(13, "周转材料", "turnover_materials", "turnover_materials"),
        bs_item(14, "其他流动资产", ["prepaid_tax", "_income_tax_overpaid", "deferred_assets"], ["prepaid_tax", "_income_tax_overpaid", "deferred_assets"]),
        bs_item(15, "流动资产合计", "total_current_assets", "total_current_assets"),
        bs_item(16, "长期债券投资", None, None),
        bs_item(17, "长期股权投资", None, None),
        bs_item(18, "固定资产原价", "fixed_assets_original", "fixed_assets_original"),
        bs_item(19, "减：累计折旧", "accumulated_depreciation", "accumulated_depreciation"),
        bs_item(20, "固定资产账面价值", "fixed_assets_net", "fixed_assets_net"),
        bs_item(21, "在建工程", None, None),
        bs_item(22, "工程物资", None, None),
        bs_item(23, "固定资产清理", None, None),
        bs_item(24, "生产性生物资产", None, None),
        bs_item(25, "无形资产", "intangible_assets_net", "intangible_assets_net"),
        bs_item(26, "开发支出", None, None),
        bs_item(27, "长期待摊费用", None, None),
        bs_item(28, "其他非流动资产", None, None),
        bs_item(29, "非流动资产合计", "total_non_current_assets", "total_non_current_assets"),
        bs_item(30, "资产合计", "total_assets", "total_assets"),
        bs_item(31, "短期借款", "short_term_borrowings", "short_term_borrowings"),
        bs_item(32, "应付票据", None, None),
        bs_item(33, "应付账款", "accounts_payable", "accounts_payable"),
        bs_item(34, "预收账款", "advance_receipts", "advance_receipts"),
        bs_item(35, "应付职工薪酬", "salaries_payable", "salaries_payable"),
        bs_item(36, "应交税费", TAX_PAYABLE_FIELD, TAX_PAYABLE_FIELD),
        bs_item(37, "应付利息", None, None),
        bs_item(38, "应付利润", None, None),
        bs_item(39, "其他应付款", "other_payable", "other_payable"),
        bs_item(40, "其他流动负债", None, None),
        bs_item(41, "流动负债合计", "total_current_liabilities", "total_current_liabilities"),
        bs_item(42, "长期借款", "long_term_borrowings", "long_term_borrowings"),
        bs_item(43, "长期应付款", None, None),
        bs_item(44, "递延收益", None, None),
        bs_item(45, "其他非流动负债", None, None),
        bs_item(46, "非流动负债合计", "total_non_current_liabilities", "total_non_current_liabilities"),
        bs_item(47, "负债合计", "total_liabilities", "total_liabilities"),
        bs_item(48, "实收资本（或股本）", "paid_in_capital", "paid_in_capital"),
        bs_item(49, "资本公积", "capital_reserve", "capital_reserve"),
        bs_item(50, "盈余公积", "surplus_reserve", "surplus_reserve"),
        bs_item(51, "未分配利润", ["retained_earnings", "period_profit"], ["retained_earnings", "period_profit"]),
        bs_item(52, "所有者权益（或股东权益）合计", "total_equity", "total_equity"),
        bs_item(53, "负债和所有者权益（或股东权益）总计", "total_liabilities_and_equity", "total_liabilities_and_equity"),
    ]

    # 利润表（会小企02表）
    income_statement = [
        is_item(1, "一、营业收入", "revenue", "revenue", "revenue"),
        is_item(2, "减：营业成本", "cost_of_goods_sold", "cost_of_goods_sold", "cost_of_goods_sold"),
        is_item(3, "税金及附加", "tax_surcharges", "tax_surcharges", "tax_surcharges"),
        is_item(4, "其中：消费税", "consumption_tax", "consumption_tax", "consumption_tax"),
        is_item(5, "营业税", None, None, None),
        is_item(6, "城市维护建设税", "urban_construction_tax_l1", "urban_construction_tax_l1", "urban_construction_tax_l1"),
        is_item(7, "资源税", "resource_tax", "resource_tax", "resource_tax"),
        is_item(8, "土地增值税", "land_appreciation_tax", "land_appreciation_tax", "land_appreciation_tax"),
        is_item(9, "城镇土地使用税、房产税、车船税、印花税", ["property_tax", "land_use_tax", "vehicle_vessel_tax", "stamp_tax"], ["property_tax", "land_use_tax", "vehicle_vessel_tax", "stamp_tax"], ["property_tax", "land_use_tax", "vehicle_vessel_tax", "stamp_tax"]),
        is_item(10, "教育费附加、矿产资源补偿费、排污费", ["education_surcharge_l1", "local_education_surcharge_l1", "environmental_tax"], ["education_surcharge_l1", "local_education_surcharge_l1", "environmental_tax"], ["education_surcharge_l1", "local_education_surcharge_l1", "environmental_tax"]),
        is_item(11, "销售费用", "selling_expenses", "selling_expenses", "selling_expenses"),
        is_item(12, "其中：商品维修费", "goods_repair", "goods_repair", "goods_repair"),
        is_item(13, "广告费和业务宣传费", "advertising", "advertising", "advertising"),
        is_item(14, "管理费用", "administrative_expenses", "administrative_expenses", "administrative_expenses"),
        is_item(15, "其中：开办费", "startup", "startup", "startup"),
        is_item(16, "业务招待费", "entertainment", "entertainment", "entertainment"),
        is_item(17, "研究费用", "research", "research", "research"),
        is_item(18, "财务费用", "financial_expenses", "financial_expenses", "financial_expenses"),
        is_item(19, "其中：利息费用（收入以“-”号填列）", "interest_net_expense", "interest_net_expense", "interest_net_expense"),
        is_item(20, "加：投资收益（损失以“-”号填列）", None, None, None),
        is_item(21, "二、营业利润（亏损以“-”号填列）", "operating_profit", "operating_profit", "operating_profit"),
        is_item(22, "加：营业外收入", "non_operating_income", "non_operating_income", "non_operating_income"),
        is_item(23, "其中：政府补助", None, None, None),
        is_item(24, "减：营业外支出", "non_operating_expense", "non_operating_expense", "non_operating_expense"),
        is_item(25, "其中：坏账损失", None, None, None),
        is_item(26, "无法收回的长期债券投资损失", None, None, None),
        is_item(27, "无法收回的长期股权投资损失", None, None, None),
        is_item(28, "自然灾害等不可抗力因素造成的损失", None, None, None),
        is_item(29, "税收滞纳金", "tax_late_fee", "tax_late_fee", "tax_late_fee"),
        is_item(30, "三、利润总额（亏损总额以“-”号填列）", "gross_profit_total", "gross_profit_total", "gross_profit_total"),
        is_item(31, "减：所得税费用", "income_tax_expense", "income_tax_expense", "income_tax_expense"),
        is_item(32, "四、净利润（净亏损以“-”号填列）", "net_profit", "net_profit", "net_profit"),
    ]
    for row in income_statement:
        row['source'] = '正式损益凭证发生额，排除月结年结'
        if row['line_no'] == 19:
            row['source'] = '用户确认的银行业务6603分录，含冲红，收入以负号列示'
            for column, source in [('period', is_period), ('cumulative', is_cumulative), ('prior', is_prior)]:
                row[column + '_move_ids'] = source['financial_detail_move_ids']

    # 现金流量表（会小企03表）
    # 按 CF01~CF19 明细项目取数，其余为计算项
    cash_flow_statement = [
        cf_item(1, "销售产成品、商品、提供劳务收到的现金", "CF01", "CF01", "CF01"),
        cf_item(2, "收到其他与经营活动有关的现金", "CF02", "CF02", "CF02"),
        cf_item(3, "购买原材料、商品、接受劳务支付的现金", "CF03", "CF03", "CF03"),
        cf_item(4, "支付的职工薪酬", "CF04", "CF04", "CF04"),
        cf_item(5, "支付的税费", "CF05", "CF05", "CF05"),
        cf_item(6, "支付其他与经营活动有关的现金", "CF06", "CF06", "CF06"),
        cf_item(7, "经营活动产生的现金流量净额", ("operating_activities", "net"), ("operating_activities", "net"), ("operating_activities", "net")),
        cf_item(8, "收回短期投资、长期债券投资和长期股权投资收到的现金", "CF08", "CF08", "CF08"),
        cf_item(9, "取得投资收益收到的现金", "CF09", "CF09", "CF09"),
        cf_item(10, "处置固定资产、无形资产和其他非流动资产收回的现金净额", "CF10", "CF10", "CF10"),
        cf_item(11, "短期投资、长期债券投资和长期股权投资支付的现金", "CF11", "CF11", "CF11"),
        cf_item(12, "购建固定资产、无形资产和其他非流动资产支付的现金", "CF12", "CF12", "CF12"),
        cf_item(13, "投资活动产生的现金流量净额", ("investing_activities", "net"), ("investing_activities", "net"), ("investing_activities", "net")),
        cf_item(14, "取得借款收到的现金", "CF14", "CF14", "CF14"),
        cf_item(15, "吸收投资者投资收到的现金", "CF15", "CF15", "CF15"),
        cf_item(16, "偿还借款本金支付的现金", "CF16", "CF16", "CF16"),
        cf_item(17, "偿还借款利息支付的现金", "CF17", "CF17", "CF17"),
        cf_item(18, "分配利润支付的现金", "CF18", "CF18", "CF18"),
        cf_item(19, "筹资活动产生的现金流量净额", ("financing_activities", "net"), ("financing_activities", "net"), ("financing_activities", "net")),
        cf_item(20, "四、现金净增加额", "net_cash_flow", "net_cash_flow", "net_cash_flow"),
        cf_item(21, "加：期初现金余额", "beginning_cash_balance", "beginning_cash_balance", "beginning_cash_balance"),
        cf_item(22, "五、期末现金余额", "ending_cash_balance", "ending_cash_balance", "ending_cash_balance"),
    ]

    for item in balance_sheet:
        if item['line_no'] == 13:
            item['source'] = '官方表样固有行次；本账套未配置1411周转材料科目，取数恒0'
        elif item['line_no'] not in (10, 11, 12):
            item['source'] = '正式科目及报表汇总'
        else:
            item['source'] = '正式库存科目，排除未细分的历史期初'
        for column, label in [('end', '期末'), ('start', '年初')]:
            item[column + '_status'] = 'known'
            # 存货缺分类依据只可能落在原材料/在产品/库存商品三行；第13行本账套没有
            # 对应科目，恒0是有依据的取值，标成待确认会逼用户去"确认"一个不会有数的行。
            if item['line_no'] in (10, 11, 12) and inventory_gaps[label]:
                item[column + '_status'] = 'pending'
                if item[column + '_amount'] == 0:
                    item[column + '_amount'] = None
    for column, label, source in [('period', '本期', is_period), ('cumulative', '本年累计', is_cumulative), ('prior', '上年', is_prior)]:
        if (report_type == 'annual' and column == 'period') or (report_type != 'annual' and column == 'prior'):
            continue
        for code, lines, title in [(ADMINISTRATIVE_EXPENSES, (15, 16, 17), '管理费用'), (SELLING_EXPENSES, (12, 13), '销售费用')]:
            unknown = source['expense_details']['unknown'][code]
            if unknown:
                issues.append({'code': 'expense_detail_classification_missing', 'item': label + title + '明细',
                    'amount': None, 'sources': unknown, 'message': f'{label}{title}有未细分的凭证来源，相关其中项待确认'})
                for row in income_statement:
                    if row['line_no'] in lines:
                        row[column + '_status'] = 'pending'
                        if row[column + '_amount'] == 0:
                            row[column + '_amount'] = None
        if source.get('financial_unclassified'):
            issues.append({'code': 'financial_classification_missing', 'item': label + '财务费用明细',
                'amount': str(source['financial_unclassified']), 'message': f'{label}财务费用还有未分类来源，不能全部当作利息'})
            interest = next(row for row in income_statement if row['line_no'] == 19)
            interest[column + '_status'] = 'pending'
            if interest[column + '_amount'] == 0:
                interest[column + '_amount'] = None
        # 营业外收入明细（23）：只有汇总来源时待确认。
        if source.get('non_operating_income'):
            issues.append({'code': 'income_detail_classification_missing', 'item': label + '营业外收入明细',
                'amount': str(source['non_operating_income']), 'message': f'{label}营业外收入只有汇总来源，明细待确认，不能填0或根据摘要猜分类'})
            for row in income_statement:
                if row['line_no'] == 23:
                    row[column + '_amount'] = None
                    row[column + '_status'] = 'pending'

        # 营业外支出明细（25-28）：6701 的细分仍未确认；第29行走独立分类，不跟着一起清零。
        unclassified = source.get('non_operating_expense_unclassified') or []
        other = _d(source.get('non_operating_expense_other', 0))
        if other or unclassified:
            issues.append({'code': 'income_detail_classification_missing', 'item': label + '营业外支出明细',
                'amount': str(source.get('non_operating_expense_other', 0)),
                'sources': unclassified,
                'message': f'{label}营业外支出其他项目无法细分到坏账/自然灾害等其中项，明细待确认；税收滞纳金单独按 6711 来源判断'})
            for row in income_statement:
                if row['line_no'] in (25, 26, 27, 28):
                    row[column + '_amount'] = None
                    row[column + '_status'] = 'pending'
        late_fee_row = next(row for row in income_statement if row['line_no'] == 29)
        if unclassified:
            issues.append({'code': 'income_detail_classification_missing', 'item': label + '税收滞纳金',
                'amount': None, 'sources': unclassified,
                'message': f'{label}营业外支出含未分类来源，不能把 6711 全部余额当滞纳金；请核对凭证来源、个人垫付业务性质和历史分类，来源不清显示待确认'})
            late_fee_row[column + '_amount'] = None
            late_fee_row[column + '_status'] = 'pending'
        else:
            late_fee_row[column + '_status'] = 'known'
    for column, label, source in [('period', '本期', cf_period), ('cumulative', '本年累计', cf_cumulative), ('prior', '上年', cf_prior)]:
        if (report_type == 'annual' and column == 'period') or (report_type != 'annual' and column == 'prior'):
            continue
        if source['cash_balance_diff']:
            issues.append({'code': 'cash_flow_unbalanced', 'item': label + '现金流量表',
                'amount': str(source['cash_balance_diff']), 'message': f'{label}现金流期末与独立账面货币资金不一致，请核对现金流水来源'})
        if source['classification_issues']:
            issues.append({'code': 'cash_flow_classification_missing', 'item': label + '现金流分类', 'amount': None,
                'sources': source['classification_issues'], 'message': f'{label}存在缺少正式细分的现金流水，请核对来源，不能按摘要或活动大类猜行次'})
            for row in cash_flow_statement:
                if row['line_no'] not in (20, 21, 22):
                    row[column + '_status'] = 'pending'
                    row[column + '_amount'] = None
        for row in cash_flow_statement:
            row[column + '_sources'] = source['detail_sources'].get(f"CF{row['line_no']:02}", [])
    for label, values in [('期末', bs_end), ('年初', bs_start)]:
        # @verifies: 总资产 对 总负债和所有者权益（AS-01 借贷平衡在报表侧的读数）。
        # 差值非零即出 balance_sheet_unbalanced 提示；这是校验不是派生，不许下沉引擎。
        diff = (_d(values['total_assets']) - _d(values['total_liabilities_and_equity'])).quantize(Q2)
        if diff:
            issues.append({'code': 'balance_sheet_unbalanced', 'item': label + '资产负债表', 'amount': str(diff),
                'message': f'{label}资产与负债权益相差{diff}元，请按正式业务核实，不改费用凑平'})
    if sn_end.ledger is None:
        issues.append({'code': 'ledger_missing', 'item': '会计账簿', 'amount': None,
            'message': '尚未建立会计账簿，账面金额未知，不能当作0或导出为已核对报表'})
        for item in balance_sheet:
            for column in ('end', 'start'):
                item[column + '_amount'] = None
                item[column + '_status'] = 'pending'
        for item in income_statement + cash_flow_statement:
            for column in ('period', 'cumulative', 'prior'):
                item[column + '_amount'] = None

    from services.business_readiness import business_precheck
    issues.extend(business_precheck(db, account_id, datetime.strptime(end_date, "%Y-%m-%d").date()))

    report = {
        'account_id': account_id,
        "report_type": report_type,
        "taxpayer_id": (account.taxpayer_id_l1 or "") if account else "",
        "taxpayer_name": (account.taxpayer_name_l1 or account.name or "") if account else "",
        "period_start": start_date,
        "period_end": end_date,
        'periods': periods,
        "balance_sheet": balance_sheet,
        "income_statement": income_statement,
        "cash_flow_statement": cash_flow_statement,
        'precheck': {'ready': not issues, 'issues': issues},
    }
    from services.report_metrics import asset_quarter_metrics
    report['asset_quarters'] = asset_quarter_metrics(db, account_id, end_date)
    report['prepared_fingerprint'] = report_fingerprint(report)
    return report
