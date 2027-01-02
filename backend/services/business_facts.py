"""业务事实状态的唯一解析入口：能推导的先推导，人工记录必须带来源和更新时间。

- 领用状态（在库/已领用/备用）：优先按库存流水推导；人工记录只作补充或更正。
- 报销状态（未报销/已报销）：优先按个人垫付的偿还记录推导。
同一事实只保留一个人工记录（唯一约束）；人工记录与推导不一致时显示「待核对」，
不自动合并、不改动账面金额。
"""
import logging
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import func

import models
from models_facts import BusinessFactRecord
from enums import (EVIDENCE_SOURCE_TYPE_LABELS, LABOR_ENGAGEMENT_CONFIRMED_VALUES,
                   LaborEngagement, ProjectCostEntryType)
from errors import BusinessError, ErrorCode
from schemas.business_fact import FACT_VALUES
from utils import Q2, end_of_day
from utils.price import ROUND_HALF_UP
from operation_result import EntityType

# 录入方式的值与标签唯一入口在 enums.EvidenceSourceType；这里只沿用既有名字，不另抄一份
SOURCE_TYPES = EVIDENCE_SOURCE_TYPE_LABELS
FACT_KINDS = {
    'usage': ('领用状态', FACT_VALUES['usage']),
    'reimbursement': ('报销状态', FACT_VALUES['reimbursement']),
    'labor_engagement': ('用工性质', FACT_VALUES['labor_engagement']),
}
SUBJECT_TYPES = {
    'product': '商品/材料',
    EntityType.PERSONAL_ADVANCE.value: '个人垫付',
    EntityType.PROJECT_COST_ENTRY.value: '项目成本归集行',
}
# 事实类型 → 允许挂载的对象类型；人工记录只能挂在被指定的对象上。
# 用工性质（labor_engagement）是人工事实：一次性劳务还是长期雇佣由人判定，
# 系统不推导也不给默认值（ADR-0007/#165 拍板③），判定依据随记录写入来源与证据。
FACT_SUBJECT_TYPES = {
    'usage': 'product',
    'reimbursement': EntityType.PERSONAL_ADVANCE.value,
    'labor_engagement': EntityType.PROJECT_COST_ENTRY.value,
}
DERIVED_SOURCE = 'derived'
RECORDED_SOURCE = 'recorded'
CONFLICT_SOURCE = 'conflict'
CONFLICT_VALUE = '待核对'


def _cutoff(as_of):
    return end_of_day(datetime.combine(as_of, datetime.min.time()))


def _subject(db, account_id, subject_type, subject_id):
    if subject_type == EntityType.PRODUCT.value:
        row = db.query(models.Product).filter_by(account_id=account_id, id=subject_id).first()
        return row, (f'{row.name}（{row.sku}）' if row and row.sku else row.name if row else None)
    if subject_type == EntityType.PERSONAL_ADVANCE.value:
        row = db.query(models.PersonalAdvance).filter_by(account_id=account_id, id=subject_id).first()
        return row, (f'垫付单 {row.advance_no} · {row.advancer_name}' if row else None)
    if subject_type == EntityType.PROJECT_COST_ENTRY.value:
        row = db.query(models.ProjectCostEntry).filter_by(account_id=account_id, id=subject_id).first()
        return row, (f'项目成本归集行 #{row.id}（{row.notes or "无备注"}）' if row else None)
    return None, None


def derived_usage(db, account_id, product_id, as_of):
    """按库存流水净数量推导领用状态；无流水时不猜。"""
    rows = db.query(models.StockMove.quantity_l1, models.StockMove.move_date_l1).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.product_id == product_id,
        models.StockMove.move_date_l1 <= _cutoff(as_of),
    ).all()
    if not rows:
        return None
    net = sum(int(row[0] or 0) for row in rows)
    dates = [row[1] for row in rows if row[1] is not None]
    basis = f'按库存流水推导：截至 {as_of} 净数量 {net} 件'
    if dates:
        basis += f'，最近流水 {max(dates).date()}'
    return {'value': '在库' if net > 0 else '已领用', 'basis': basis,
            'quantity': net, 'move_count': len(rows)}


def derived_reimbursement(db, account_id, advance, as_of):
    """按偿还分配明细推导报销状态；部分偿还未满额时仍为未报销。

    归属真相源是分配明细（#305）：活跃分配行（未回滚）且其偿还记录未冲红、
    偿还日期截至 as_of 才计入已偿还。
    """
    if advance.is_reversed:
        return None
    rows = db.query(
        models.PersonalAdvanceRepaymentAllocation,
        models.PersonalAdvanceRepayment,
    ).join(
        models.PersonalAdvanceRepayment,
        models.PersonalAdvanceRepayment.id == models.PersonalAdvanceRepaymentAllocation.repayment_id,
    ).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance.id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed.is_(False),
        models.PersonalAdvanceRepayment.is_reversed.is_(False),
        models.PersonalAdvanceRepayment.repayment_date_l1 <= _cutoff(as_of),
    ).order_by(models.PersonalAdvanceRepayment.id).all()
    paid = sum((allocation.amount_l1 for allocation, _ in rows), Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP)
    amount = advance.amount.quantize(Q2, rounding=ROUND_HALF_UP)
    repayment_ids = sorted({repayment.id for _, repayment in rows})
    basis = f'按垫付偿还记录推导：{advance.advance_no} 金额 {amount} 元，已偿还 {paid} 元（{len(repayment_ids)} 笔）'
    return {'value': '已报销' if paid >= amount else '未报销', 'basis': basis,
            'amount': str(amount), 'paid': str(paid), 'remaining': str((amount - paid).quantize(Q2, rounding=ROUND_HALF_UP)),
            'repayment_ids': repayment_ids}


def _derive(db, account_id, subject_type, subject_id, fact_kind, as_of):
    if fact_kind == 'usage' and subject_type == EntityType.PRODUCT.value:
        return derived_usage(db, account_id, subject_id, as_of)
    if fact_kind == 'reimbursement' and subject_type == EntityType.PERSONAL_ADVANCE.value:
        advance = db.query(models.PersonalAdvance).filter_by(account_id=account_id, id=subject_id).first()
        return derived_reimbursement(db, account_id, advance, as_of) if advance else None
    return None


def _compatible(fact_kind, recorded, derived):
    """备用属于在库的一种用途，视为一致；其余状态必须完全一致。"""
    if recorded == derived:
        return True
    return fact_kind == 'usage' and recorded == '备用' and derived == '在库'


def _recorded_detail(record):
    return {
        'value': record.value,
        'source_type': record.source_type,
        'source_label': SOURCE_TYPES[record.source_type],
        'source_detail': record.source_detail,
        'updated_at': record.updated_at.isoformat() if record.updated_at else None,
        'confirmed': bool(record.confirmed),
    }


def resolve_fact(fact_kind, derived, record):
    """合并推导值与人工记录；冲突时只返回「待核对」并保留双方依据。"""
    label, _values = FACT_KINDS[fact_kind]
    if record is None:
        if derived is None:
            return None
        return {
            'fact_kind': fact_kind, 'fact_label': label, 'value': derived['value'],
            'source': DERIVED_SOURCE, 'source_type': DERIVED_SOURCE, 'source_label': '系统推导',
            'source_detail': derived['basis'], 'basis': derived['basis'],
            'updated_at': None, 'confirmed': True, 'conflict': False,
            'derived': derived,
        }
    item = {
        'fact_kind': fact_kind, 'fact_label': label, 'value': record.value,
        'source': RECORDED_SOURCE, 'source_type': record.source_type,
        'source_label': SOURCE_TYPES[record.source_type], 'source_detail': record.source_detail,
        'basis': derived['basis'] if derived else None,
        'updated_at': record.updated_at.isoformat() if record.updated_at else None,
        'confirmed': (is_confirmed_labor_fact(record) if fact_kind == 'labor_engagement'
                      else bool(record.confirmed)), 'conflict': False,
        'recorded': _recorded_detail(record), 'derived': derived,
    }
    if derived is not None and not _compatible(fact_kind, record.value, derived['value']):
        item.update(value=CONFLICT_VALUE, source=CONFLICT_SOURCE, conflict=True,
                    recorded=_recorded_detail(record), derived=derived)
    return item


def _with_subject(db, account_id, item, subject_type, subject_id):
    _row, name = _subject(db, account_id, subject_type, subject_id)
    return {**item, 'subject_type': subject_type, 'subject_id': subject_id, 'subject_name': name,
            'subject_label': SUBJECT_TYPES[subject_type]}


def list_business_facts(db, account_id, as_of):
    """已确认、未确认和待核对分开返回；查询失败明确报错，不返回空清单。"""
    try:
        if not isinstance(as_of, date):
            raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID)
        records = db.query(BusinessFactRecord).filter_by(account_id=account_id).order_by(
            BusinessFactRecord.subject_type, BusinessFactRecord.subject_id, BusinessFactRecord.fact_kind).all()
        recorded_keys = {(row.subject_type, row.subject_id, row.fact_kind) for row in records}
        items = []
        for record in records:
            derived = _derive(db, account_id, record.subject_type, record.subject_id, record.fact_kind, as_of)
            item = resolve_fact(record.fact_kind, derived, record)
            if item:
                items.append(_with_subject(db, account_id, item, record.subject_type, record.subject_id))
        advances = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.account_id == account_id,
            models.PersonalAdvance.is_reversed.is_(False),
            models.PersonalAdvance.advance_date_l1 <= _cutoff(as_of),
        ).order_by(models.PersonalAdvance.id).all()
        for advance in advances:
            if (EntityType.PERSONAL_ADVANCE.value, advance.id, 'reimbursement') in recorded_keys:
                continue
            derived = derived_reimbursement(db, account_id, advance, as_of)
            item = resolve_fact('reimbursement', derived, None)
            if item:
                items.append(_with_subject(db, account_id, item, EntityType.PERSONAL_ADVANCE.value, advance.id))
        usage_rows = db.query(
            models.StockMove.product_id,
            models.Product.name,
            models.Product.sku,
            func.sum(models.StockMove.quantity_l1),
            func.max(models.StockMove.move_date_l1),
            func.count(models.StockMove.id),
        ).join(models.Product, models.Product.id == models.StockMove.product_id).filter(
            models.StockMove.account_id == account_id,
            models.Product.account_id == account_id,
            models.StockMove.move_date_l1 <= _cutoff(as_of),
        ).group_by(models.StockMove.product_id, models.Product.name, models.Product.sku).all()
        for product_id, name, sku, net, last_date, move_count in usage_rows:
            if (EntityType.PRODUCT.value, product_id, 'usage') in recorded_keys:
                continue
            net = int(net or 0)
            basis = f'按库存流水推导：截至 {as_of} 净数量 {net} 件'
            if last_date is not None:
                basis += f'，最近流水 {last_date.date()}'
            derived = {'value': '在库' if net > 0 else '已领用', 'basis': basis,
                       'quantity': net, 'move_count': int(move_count)}
            item = resolve_fact('usage', derived, None)
            if item:
                item.update(subject_type=EntityType.PRODUCT.value, subject_id=product_id,
                            subject_name=f'{name}（{sku}）' if sku else name,
                            subject_label=SUBJECT_TYPES['product'])
                items.append(item)
        conflicts = [item for item in items if item['conflict']]
        unconfirmed = [item for item in items if not item['conflict'] and not item['confirmed']]
        confirmed = [item for item in items if not item['conflict'] and item['confirmed']]
        return {
            'as_of': as_of.isoformat(), 'confirmed': confirmed, 'unconfirmed': unconfirmed,
            'conflicts': conflicts, 'total': len(items),
            'note': '系统推导优先于人工记录；两者冲突显示「待核对」，不自动合并、不改账面金额。'
                    '人工记录必须注明来源和依据，未确认项不当作已确认事实。',
        }
    except BusinessError:
        raise
    except Exception:
        logging.getLogger('inventory').exception('业务事实查询失败')
        raise BusinessError(code=ErrorCode.FACT_QUERY_FAILED)


def validate_fact_input(db, account_id, *, subject_type, subject_id, fact_kind, value, source_type, source_detail, confirmed):
    """唯一人工事实输入校验，返回实际对象与已校验的字面值、依据。"""
    if type(confirmed) is not bool:
        raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID,
                            data={'details': '必须明确是否已经核对确认，不替用户确认'})
    if subject_type not in SUBJECT_TYPES or fact_kind not in FACT_KINDS:
        raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID, data={'details': '对象类型或事实类型不在允许范围'})
    expected_subject = FACT_SUBJECT_TYPES[fact_kind]
    if subject_type != expected_subject:
        raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID, data={
            'details': f'{FACT_KINDS[fact_kind][0]}只能记录在{SUBJECT_TYPES[expected_subject]}上'})
    value = (value or '').strip()
    if value not in FACT_KINDS[fact_kind][1]:
        raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID,
                            data={'details': f'{FACT_KINDS[fact_kind][0]}只能是：' + '、'.join(FACT_KINDS[fact_kind][1])})
    if source_type not in SOURCE_TYPES:
        raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID,
                            data={'details': '来源只能是：' + '、'.join(SOURCE_TYPES.values())})
    source_detail = (source_detail or '').strip()
    if not source_detail:
        raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID, data={'details': '人工记录必须写明来源和依据'})
    subject, _ = _subject(db, account_id, subject_type, subject_id)
    if subject is None:
        raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID, data={'details': '对象不属于当前账本或不存在'})
    if fact_kind == 'labor_engagement':
        if subject.entry_type != ProjectCostEntryType.LABOR:
            raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID, data={'details': '用工性质只能记录在人工归集行'})
        project = db.query(models.Project.id).filter(
            models.Project.id == subject.project_id, models.Project.account_id == account_id).first()
        if project is None:
            raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID, data={'details': '原人工归集行项目归属不明'})
        if confirmed and value == LaborEngagement.PENDING:
            raise BusinessError(code=ErrorCode.FACT_INPUT_INVALID, data={'details': '待核用工性质不能标为已确认'})
    return subject, value, source_detail


def recorded_fact(db, account_id, subject_type, subject_id, fact_kind):
    """同一本账、同一真实对象、同一事实类型的持久当前记录。"""
    return db.query(BusinessFactRecord).filter_by(account_id=account_id, subject_type=subject_type,
                                                 subject_id=subject_id, fact_kind=fact_kind).one_or_none()


def is_confirmed_labor_fact(record) -> bool:
    """只认可实际记录、明确已确认、正式性质及已有依据；缺记录不是一个已确认值。"""
    return (record is not None and record.confirmed is True
            and record.value in LABOR_ENGAGEMENT_CONFIRMED_VALUES
            and record.source_type in SOURCE_TYPES
            and isinstance(record.source_detail, str)
            and bool(record.source_detail.strip()))


def record_fact(db, account_id, operator, *, subject_type, subject_id, fact_kind, value,
                source_type, source_detail, confirmed):
    """写入或更正人工记录；同一事实只保留一个当前记录。"""
    _, value, source_detail = validate_fact_input(db, account_id, subject_type=subject_type, subject_id=subject_id,
                                   fact_kind=fact_kind, value=value, source_type=source_type,
                                   source_detail=source_detail, confirmed=confirmed)
    row = recorded_fact(db, account_id, subject_type, subject_id, fact_kind)
    if row is None:
        row = BusinessFactRecord(account_id=account_id, subject_type=subject_type, subject_id=subject_id,
                                 fact_kind=fact_kind, value=value, source_type=source_type,
                                 source_detail=source_detail, confirmed=confirmed, operator=operator)
        db.add(row)
    else:
        row.value = value
        row.source_type = source_type
        row.source_detail = source_detail
        row.confirmed = confirmed
        row.operator = operator
        row.updated_at = datetime.now()
    db.flush()
    return row


def fact_item(db, account_id, row, as_of):
    """单条记录解析结果，供写入命令回读。"""
    derived = _derive(db, account_id, row.subject_type, row.subject_id, row.fact_kind, as_of)
    item = resolve_fact(row.fact_kind, derived, row)
    return _with_subject(db, account_id, item, row.subject_type, row.subject_id) if item else None


def recorded_value(db, account_id, subject_type, subject_id, fact_kind):
    """当前人工记录原文；无记录返回 None（不推导、不猜），不可作为已确认判据。

    与 record_fact 同一唯一约束键（账本+对象+事实类型），读侧不另写第二套查询口径。
    """
    row = recorded_fact(db, account_id, subject_type, subject_id, fact_kind)
    return row.value if row is not None else None
