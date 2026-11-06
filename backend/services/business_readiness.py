"""报表与待办共用的业务缺项查询，不修改会计数据。"""
import calendar
from datetime import date, datetime
from decimal import Decimal
from sqlalchemy import func, case
import models
from utils import Q2, end_of_day
from utils.price import ROUND_HALF_UP
from operation_result import EntityType


def missing_depreciation(db, account_id, as_of):
    """从正式折旧流水找缺期，不以累计缓存代表逐月已完成。"""
    result = []
    for asset in db.query(models.FixedAsset).filter_by(account_id=account_id, status='在用'):
        entries = db.query(models.FixedAssetDepreciation).filter_by(account_id=account_id, asset_id=asset.id).filter(
            models.FixedAssetDepreciation.period <= as_of.strftime('%Y-%m')).all()
        recorded = {row.period for row in entries}
        total = sum((row.amount_l2 for row in entries), Decimal('0'))
        if total >= asset.original_value_l1 * (1 - asset.salvage_rate_l3):
            continue
        month = date(asset.start_date_l1.year + (asset.start_date_l1.month == 12), asset.start_date_l1.month % 12 + 1, 1)
        missing = []
        while month < as_of.replace(day=1) or (month == as_of.replace(day=1) and as_of.day == calendar.monthrange(as_of.year, as_of.month)[1]):
            if month.strftime('%Y-%m') not in recorded:
                missing.append(month.strftime('%Y-%m'))
            month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
        if missing:
            result.append({'asset_id': asset.id, 'asset_name': asset.name, 'periods': missing,
                'recorded_amount': str(total.quantize(Q2, rounding=ROUND_HALF_UP))})
    return result


def business_precheck(db, account_id, as_of):
    """阻止带漏折旧或未核实测试来源的报表定稿，原凭证与日志保留。"""
    issues = [{'code': 'missing_depreciation', 'item': row['asset_name'], 'amount': None, 'sources': row,
        'message': '缺少折旧流水：' + '、'.join(row['periods']) + '；请审阅资产并通过正式计提入口处理'}
        for row in missing_depreciation(db, account_id, as_of)]
    # 原因出现“测试”只表示疑似来源，不能据此自动删除、冲销或认定不是业务。
    logs = db.query(models.OperationLog).filter_by(account_id=account_id, entity_type='inventory', operation='adjust').filter(
        models.OperationLog.detail.contains('测试')).all()
    for log in logs:
        source = log.business_source
        if source is not None and source.get('status') == 'no_ledger_movement':
            continue
        source_date = None
        if source is not None and source.get('status') == 'posted' and source.get('date'):
            try:
                source_date = date.fromisoformat(source['date'])
            except (TypeError, ValueError):
                source_date = None
        if source is not None and source_date is not None and source_date > as_of:
            continue
        if source is None or source_date is None or source.get('status') != 'posted' or not source.get('id'):
            issues.append({'code': 'suspicious_source', 'item': '旧库存测试来源待核实', 'amount': None,
                'sources': {'log_id': log.id, 'product_id': log.entity_id, 'detail': log.detail},
                'message': '旧日志缺少具体调整编号和业务日期，请人工核对原始流水；不能用商品净额推断此来源已清除'})
            continue
        # 只合计该具体调整及对应反向流水，其他调整不能抵消它。
        # total_cost_l2 是金额绝对值，定号只看 quantity_l1（与 AS-03、balance_sheet 同一写法）
        amount = db.query(func.sum(case((models.StockMove.quantity_l1 > 0, func.abs(models.StockMove.total_cost_l2)),
            else_=-func.abs(models.StockMove.total_cost_l2)))).filter(models.StockMove.account_id == account_id,
            models.StockMove.product_id == log.entity_id,
            models.StockMove.source_id == source['id'],
            models.StockMove.source_type.in_((EntityType.INVENTORY_ADJUSTMENT.value, 'inventory_adjustment_reversal')),
            models.StockMove.move_date_l1 <= end_of_day(datetime.combine(as_of, datetime.min.time()))).scalar()
        # SQLite 的 SUM 对整数金额返回 int，不裹 Decimal 会在下面 quantize 处崩（SSoT §4.1）
        amount = None if amount is None else Decimal(str(amount))
        if amount is not None and amount != 0:
            issues.append({'code': 'suspicious_source', 'item': '疑似测试库存来源', 'amount': str(amount.quantize(Q2, rounding=ROUND_HALF_UP)),
                'sources': {'log_id': log.id, 'product_id': log.entity_id, 'detail': log.detail, 'business_source': source},
                'message': '库存调整原因含测试且仍有账面净额，请核对原始业务；定稿前保留来源和审计轨迹，不自动删除凭证'})
    return issues
