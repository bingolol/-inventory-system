"""#38 报表解释与警告共享契约服务。

四张表、一个入口：
- 警告只存定位与差额，决定只写 TodoDecision；
- 来源只写 ReportSourceLink；
- 基准和说明草稿只追加修订；
- 当前未保存报表用 anchor_key，保存版本用 version_id。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable

from sqlalchemy.orm import Session

from enums import ReportBaselineStatus, ReportDifferenceScope, ReportExplanationStatus
from errors import BusinessError, ErrorCode
from models_reporting import (
    ReportBaselineDecision, ReportExplanationDraft, ReportSourceLink, ReportWarning,
)
from models_todos import TodoDecision
from source_ref import SourceRef
from services.report_identity import report_fingerprint
from services.report_versions import current_report, load_version
from services.todo_decisions import append_decision, current_revision
from utils import Q2, _d
from utils.price import MONEY_TOLERANCE, WAN_YUAN_QUANT

SOURCE_VALUES = {'external_tax_page', 'internal_check', 'user_note'}
CATEGORY_VALUES = {'pending_confirm', 'must_fix', 'verify', 'explainable'}
UNIT_QUANT = {'元': Decimal('0.01'), '万元': WAN_YUAN_QUANT}
STATEMENTS = ('balance_sheet', 'income_statement', 'cash_flow_statement')
STATEMENT_LABELS = {
    'balance_sheet': '资产负债表（会小企01表）',
    'income_statement': '利润表（会小企02表）',
    'cash_flow_statement': '现金流量表（会小企03表）',
}
STATEMENT_PREFIX = {'balance_sheet': 'BS', 'income_statement': 'IS', 'cash_flow_statement': 'CF'}
DEFAULT_COLUMN = {
    'balance_sheet': 'end_amount',
    'income_statement': 'period_amount',
    'cash_flow_statement': 'period_amount',
}
_AMOUNT_CLEAN = re.compile(r'[\s,，¥￥元]')
_ANCHOR_PATTERN = re.compile(r'^(monthly|quarterly|annual):(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})$')
_UNSET = object()  # 区分“未传来源链接”与“已传入空列表”


def warning_task_key(warning_id: int) -> str:
    return f'report-warning:{warning_id}'


def anchor_key(report_type: str, period_start: str, period_end: str) -> str:
    return f'{report_type}:{period_start}:{period_end}'


def normalize_amount(value, unit: str = '元'):
    """Decimal 归一：去千分位/货币符号，元 2 位、万元 4 位；未知保持 None。"""
    if unit not in UNIT_QUANT:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': f'不支持的单位 {unit}，只能为元或万元'})
    if value is None:
        return None
    text = str(value).strip()
    if text == '' or text.lower() in ('none', 'null', 'unknown', '未知', '—', '-'):
        return None
    text = text.replace('万元', '').replace('元', '')
    text = _AMOUNT_CLEAN.sub('', text)
    try:
        amount = Decimal(text)
        if not amount.is_finite():
            raise InvalidOperation
        return amount.quantize(UNIT_QUANT[unit], rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': f'金额无法识别：{value}'})


def format_amount(value, unit: str = '元'):
    if value is None:
        return None
    return format(Decimal(value).quantize(UNIT_QUANT[unit], rounding=ROUND_HALF_UP), 'f')


def warning_fingerprint(account_id: int, anchor: str, report_type: str, row_code: str,
                        column_code: str, source: str, current_value,
                        expected_value, unit: str) -> str:
    current_norm = normalize_amount(current_value, unit)
    expected_norm = normalize_amount(expected_value, unit)
    payload = {
        'account_id': account_id, 'anchor_key': anchor, 'report_type': report_type,
        'row_code': row_code, 'column_code': column_code, 'source': source,
        'current_value': format_amount(current_norm, unit),
        'expected_value': format_amount(expected_norm, unit),
        'unit': unit,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def internal_warning_fingerprint(account_id: int, anchor: str, report_type: str,
                                 row_code: str, column_code: str, check_code: str,
                                 source: str = 'internal_check') -> str:
    """内部检查的稳定身份：金额变化不产生新警告，已有决定继续挂在原警告上。"""
    if source != 'internal_check':
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '内部检查指纹只能用于 internal_check 警告'})
    payload = {
        'account_id': account_id, 'anchor_key': anchor, 'report_type': report_type,
        'row_code': row_code, 'column_code': column_code, 'source': source,
        'check_code': check_code,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


CENT = MONEY_TOLERANCE  # 对外核对尾差档，引用金额容差真相源


def classify_difference(difference, *, scope: str, rounding_source: str | None = None) -> dict:
    """#30 T2 的 0.01 尾差策略，只分级、不改金额。

    - 账内（同一本账的 Decimal 数据）：任何非 0 差额都必须修正；
    - 对外核对：差额为 0 通过；|差额| ≤ 0.01 且有明确换算来源时待确认；
      >0.01 或来源未知时必须修正；
    - 任何情况都不把差额并入本期数凑平，也不把 0.01 说成税法容差。
    """
    if scope not in (ReportDifferenceScope.LEDGER, ReportDifferenceScope.EXTERNAL):
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': f'不支持的差额核对范围 {scope}'})
    if difference is None:
        return {'level': 'pending', 'category': 'pending_confirm', 'difference': None,
                'reason': '金额未知，不能按 0 判定通过'}
    amount = _d(difference).quantize(Q2, rounding=ROUND_HALF_UP)
    if amount == 0:
        return {'level': 'passed', 'category': None, 'difference': format_amount(amount),
                'reason': '差额为 0'}
    if scope == ReportDifferenceScope.EXTERNAL and abs(amount) <= CENT and rounding_source:
        return {'level': 'pending', 'category': 'pending_confirm',
                'difference': format_amount(amount),
                'reason': f'对外核对差额在 0.01 元内，且有明确换算来源（{rounding_source}），需人工确认，不自动通过'}
    if scope == ReportDifferenceScope.LEDGER:
        reason = '账内金额来自同一套 Decimal 数据，任何非 0 差额都必须修正'
    elif abs(amount) > CENT:
        reason = '对外差额超过 0.01 元，超出换算尾差范围，必须修正'
    else:
        reason = '对外差额虽在 0.01 元内，但没有明确换算来源，不能作为尾差放行'
    return {'level': 'must_fix', 'category': 'must_fix', 'difference': format_amount(amount),
            'reason': reason}


def _warning_difference(row: ReportWarning) -> Decimal | None:
    """警告里的当前值/期望值按存储单位折回元后求差；未知保持 None。"""
    if row.current_value is None or row.expected_value is None:
        return None
    factor = Decimal('10000') if row.unit == '万元' else Decimal('1')
    return ((_d(row.current_value) - _d(row.expected_value)) * factor).quantize(Q2, rounding=ROUND_HALF_UP)


def _rounding_source(row: ReportWarning) -> str | None:
    """外部差额只有能指出换算/四舍五入来源时，才允许按 0.01 尾差待确认。"""
    if row.unit == '万元':
        return '万元换算'
    text = str(row.source_text or '')
    if any(keyword in text for keyword in ('四舍五入', '尾差', 'round', '舍入')):
        return '外部来源说明'
    return None


def warning_difference_policy(row: ReportWarning) -> dict:
    """按警告来源套用 0.01 策略：内部检查按账内，外部提示按对外核对。"""
    if row.source == 'internal_check':
        return classify_difference(_warning_difference(row), scope=ReportDifferenceScope.LEDGER)
    return classify_difference(_warning_difference(row), scope=ReportDifferenceScope.EXTERNAL,
                               rounding_source=_rounding_source(row))


def _parse_anchor(anchor: str):
    matched = _ANCHOR_PATTERN.fullmatch(anchor or '')
    if not matched:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': 'anchor_key 必须为 report_type:period_start:period_end'})
    return matched.groups()


def resolve_report_target(db: Session, account_id: int, version_id: int | None = None,
                          anchor: str | None = None):
    """返回 report snapshot、version、anchor_key、fingerprint。"""
    if version_id is not None:
        version = load_version(db, account_id, version_id)
        anchor_value = anchor_key(version.report_type, version.period_start, version.period_end)
        if anchor and anchor != anchor_value:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': 'version_id 与 anchor_key 不匹配'})
        return version.snapshot, version, anchor_value, version.snapshot_sha256
    if not anchor:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '必须提供 version_id 或 anchor_key'})
    report_type, period_start, period_end = _parse_anchor(anchor)
    report = current_report(db, account_id, report_type, period_end)
    if report['period_start'] != period_start or report['period_end'] != period_end:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': 'anchor_key 与实时报表属期不一致'})
    return report, None, anchor, report_fingerprint(report)


def load_warning(db: Session, account_id: int, warning_id: int) -> ReportWarning:
    row = db.query(ReportWarning).filter_by(account_id=account_id, id=warning_id).first()
    if row is None:
        raise BusinessError(code=ErrorCode.REPORT_WARNING_NOT_FOUND, data={'warning_id': warning_id})
    return row


def _load_baseline(db: Session, account_id: int, baseline_id: int) -> ReportBaselineDecision:
    row = db.query(ReportBaselineDecision).filter_by(account_id=account_id, id=baseline_id).first()
    if row is None:
        raise BusinessError(code=ErrorCode.REPORT_BASELINE_NOT_FOUND, data={'baseline_id': baseline_id})
    return row


def _load_explanation(db: Session, account_id: int, explanation_id: int) -> ReportExplanationDraft:
    row = db.query(ReportExplanationDraft).filter_by(account_id=account_id, id=explanation_id).first()
    if row is None:
        raise BusinessError(code=ErrorCode.REPORT_EXPLANATION_NOT_FOUND,
                            data={'explanation_id': explanation_id})
    return row


def add_source_links(db: Session, account_id: int, target_type: str, target_key: str,
                     refs: list) -> list[ReportSourceLink]:
    """写入来源链接：类型与标识必须构成可回查的来源引用，空标识当场拒绝。"""
    rows = []
    for ref in refs or []:
        if target_type in ("warning","baseline","explanation"):
            from services.report_input_source import validate_input_source
            link = validate_input_source(db,account_id,ref)
        elif target_type == "report_line":
            # Internal saved-version source chain is independently generated and
            # covered by its real report evidence contract, not a public target.
            link = SourceRef(ref.source_type, ref.source_id)
        else:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":"未知报表来源目标类型"})
        amount = normalize_amount(ref.amount, '元') if getattr(ref, 'amount', None) is not None else None
        row = ReportSourceLink(
            account_id=account_id,
            target_type=target_type,
            target_key=target_key,
            source_type=link.source_type,
            source_id=str(link.source_id),
            role=ref.role,
            amount=amount,
            period=ref.period,
            as_of=ref.as_of,
            verification=ref.verification,
            note=ref.note,
        )
        db.add(row)
        rows.append(row)
    if rows:
        db.flush()
    return rows


def serialize_source_link(row) -> dict:
    """把来源链接 ORM 行转成接口返回结构；序列化形状与写入形状同源。"""
    return SourceRef(row.source_type, row.source_id).to_dict(
        id=row.id, role=row.role, amount=format_amount(row.amount),
        period=row.period, as_of=row.as_of, verification=row.verification,
        note=row.note,
    )


def list_source_links_bulk(db: Session, account_id: int, target_type: str,
                           target_keys: Iterable[str]) -> dict[str, list[dict]]:
    """一次取回多个对象的来源链接，按 target_key 分组。"""
    keys = list(target_keys)
    if not keys:
        return {}
    rows = db.query(ReportSourceLink).filter(
        ReportSourceLink.account_id == account_id,
        ReportSourceLink.target_type == target_type,
        ReportSourceLink.target_key.in_(keys),
    ).order_by(ReportSourceLink.id).all()
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row.target_key, []).append(serialize_source_link(row))
    return grouped


def list_source_links(db: Session, account_id: int, target_type: str, target_key: str) -> list[dict]:
    """取单个对象的来源链接。"""
    return list_source_links_bulk(db, account_id, target_type, [target_key]).get(target_key, [])


CONFIRMED_CATEGORIES = ('must_fix', 'verify', 'explainable')


def suggest_category(source: str, current, expected, category: str = 'pending_confirm',
                     has_confirmed: bool = False) -> tuple[str, str]:
    """统一分类建议：只提示，不写库，最终以用户决定为准。"""
    if category in CONFIRMED_CATEGORIES:
        return category, '已由用户确认'
    if has_confirmed:
        return 'explainable', '已有已确认说明，核对证据后可选择可解释'
    mismatch = current is not None and expected is not None and current != expected
    if source == 'internal_check' and mismatch:
        return 'must_fix', '内部校验不通过，且没有已确认说明'
    return 'verify', '外部提示需要核对，不能自动判定通过'


def _suggestion(row: ReportWarning, has_confirmed: bool) -> tuple[str, str]:
    return suggest_category(row.source, row.current_value, row.expected_value,
                            row.category, has_confirmed)


def warning_decision_fingerprint(row):
    payload={"identity":row.fingerprint,"current":format_amount(row.current_value,row.unit),
        "expected":format_amount(row.expected_value,row.unit),"version_id":row.version_id,
        "source_text":row.source_text,"source_url":row.source_url,"source_date":row.source_date,
        "status":row.status,"category":row.category}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def serialize_warning(db: Session, row: ReportWarning, decision: dict | None = None,
                      decision_revision: int = 0, has_confirmed: bool = False,
                      source_links=_UNSET) -> dict:
    suggested_category, suggestion_reason = _suggestion(row, has_confirmed)
    if source_links is _UNSET:
        source_links = list_source_links(
            db, row.account_id, 'warning', f'warning:{row.id}')
    policy = warning_difference_policy(row)
    return {
        'id': row.id, 'account_id': row.account_id, 'anchor_key': row.anchor_key,
        'version_id': row.version_id, 'source': row.source, 'check_code': row.check_code,
        'report_type': row.report_type,
        'period_start': row.period_start, 'period_end': row.period_end,
        'row_code': row.row_code, 'column_code': row.column_code,
        'field_label': row.field_label,
        'current_value': format_amount(row.current_value, row.unit),
        'expected_value': format_amount(row.expected_value, row.unit),
        'unit': row.unit, 'source_text': row.source_text, 'source_url': row.source_url,
        'source_date': row.source_date, 'category': row.category, 'status': row.status,
        'fingerprint': warning_decision_fingerprint(row), 'import_batch_id': row.import_batch_id,
        'seen_count': row.seen_count,
        'last_seen_at': row.last_seen_at.isoformat() if row.last_seen_at else None,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'decision': decision, 'decision_revision': decision_revision,
        'suggested_category': suggested_category,
        'suggestion_reason': suggestion_reason,
        'difference': policy['difference'],
        'difference_policy': policy,
        'source_links': source_links,
    }


def _latest_decisions(db: Session, account_id: int, warning_ids: list[int]) -> dict:
    """一次取回多条警告的最新决定，避免工作台逐条查询。"""
    if not warning_ids:
        return {}
    keys = [warning_task_key(warning_id) for warning_id in warning_ids]
    rows = db.query(TodoDecision).filter(
        TodoDecision.account_id == account_id,
        TodoDecision.task_key.in_(keys),
    ).order_by(TodoDecision.task_key, TodoDecision.revision.desc()).all()
    latest = {}
    for row in rows:
        warning_id = int(row.task_key.rsplit(':', 1)[1])
        latest.setdefault(warning_id, (row.payload, row.revision))
    return latest


def _confirmed_warning_ids(db: Session, account_id: int, warning_ids: list[int]) -> set:
    if not warning_ids:
        return set()
    rows = db.query(ReportExplanationDraft.warning_id).filter(
        ReportExplanationDraft.account_id == account_id,
        ReportExplanationDraft.warning_id.in_(warning_ids),
        ReportExplanationDraft.status == ReportExplanationStatus.CONFIRMED,
    ).all()
    return {row[0] for row in rows}


def serialize_warnings(db: Session, account_id: int, rows: list[ReportWarning]) -> list[dict]:
    warning_ids = [row.id for row in rows]
    decisions = _latest_decisions(db, account_id, warning_ids)
    confirmed = _confirmed_warning_ids(db, account_id, warning_ids)
    links = list_source_links_bulk(
        db, account_id, 'warning', [f'warning:{warning_id}' for warning_id in warning_ids])
    return [
        serialize_warning(db, row, *decisions.get(row.id, (None, 0)),
                          has_confirmed=row.id in confirmed,
                          source_links=links.get(f'warning:{row.id}', []))
        for row in rows
    ]


def upsert_internal_warning(db: Session, account_id: int, *, anchor: str, report_type: str,
                            period_start: str, period_end: str, version_id: int | None,
                            check_code: str, row_code: str, column_code: str,
                            field_label: str, current_value, expected_value,
                            source_text: str, category: str) -> tuple[ReportWarning, bool]:
    """按内部检查稳定指纹写入警告。

    重复刷新只更新金额、说明和 seen_count，分类/状态等已有决定保持不变。
    返回 (警告, 是否新建)；调用方负责统一 flush，避免循环内逐条刷新。
    """
    if category not in CATEGORY_VALUES:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': f'不支持的警告分类 {category}'})
    fingerprint = internal_warning_fingerprint(
        account_id, anchor, report_type, row_code, column_code, check_code)
    current_norm = normalize_amount(current_value, '元')
    expected_norm = normalize_amount(expected_value, '元')
    now = datetime.now()
    row = db.query(ReportWarning).filter_by(
        account_id=account_id, anchor_key=anchor, fingerprint=fingerprint,
    ).first()
    if row is not None:
        row.current_value = current_norm
        row.expected_value = expected_norm
        row.source_text = source_text
        row.last_seen_at = now
        row.seen_count = (row.seen_count or 1) + 1
        row.check_code = check_code
        if version_id is not None and row.version_id is None:
            row.version_id = version_id
        return row, False

    row = ReportWarning(
        account_id=account_id, anchor_key=anchor, version_id=version_id,
        source='internal_check', check_code=check_code, report_type=report_type,
        period_start=period_start, period_end=period_end,
        row_code=row_code, column_code=column_code,
        field_label=field_label or row_code,
        current_value=current_norm, expected_value=expected_norm,
        unit='元', source_text=source_text, source_url='', source_date='',
        category=category, status='open', fingerprint=fingerprint,
        last_seen_at=now, seen_count=1,
    )
    db.add(row)
    return row, True


def prepare_warning_import(db: Session, account_id: int, data):
    version = None
    if data.version_id is not None:
        version = load_version(db, account_id, data.version_id)
        if (version.report_type != data.report_type
                or version.period_start != data.period_start
                or version.period_end != data.period_end):
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': 'version_id 与报表类型/属期不一致'})
        derived_anchor = anchor_key(version.report_type, version.period_start, version.period_end)
        if data.anchor_key and data.anchor_key != derived_anchor:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': 'version_id 与 anchor_key 不匹配'})
        anchor = derived_anchor
    else:
        anchor = data.anchor_key or anchor_key(data.report_type, data.period_start, data.period_end)
        parsed_type, parsed_start, parsed_end = _parse_anchor(anchor)
        if (parsed_type, parsed_start, parsed_end) != (data.report_type, data.period_start, data.period_end):
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': 'anchor_key 与报表类型/属期不一致'})

    from services.report_input_source import validate_input_source
    prepared,invalid=[],[]
    for index, item in enumerate(data.items):
        try:
            current_value = normalize_amount(item.current_value, item.unit)
            expected_value = normalize_amount(item.expected_value, item.unit)
            fingerprint = warning_fingerprint(
                account_id, anchor, data.report_type, item.row_code, item.column_code,
                data.source, current_value, expected_value, item.unit,
            )
            for ref in item.source_links:
                validate_input_source(db,account_id,ref)
                if getattr(ref,"amount",None) is not None:
                    normalize_amount(ref.amount,"元")
            prepared.append((index,item,current_value,expected_value,fingerprint))
        except (BusinessError,ValueError,TypeError) as error:
            invalid.append({"index":index,"reason":str(error)})
    return version,anchor,prepared,invalid


def import_warnings(db: Session, account_id: int, data, operator: str) -> dict:
    version, anchor, prepared, invalid = prepare_warning_import(db,account_id,data)
    batch_id=uuid.uuid4().hex
    now=datetime.now()
    created,duplicates=[],[]
    for index,item,current_value,expected_value,fingerprint in prepared:
        with db.begin_nested():
            existing = db.query(ReportWarning).filter_by(
                account_id=account_id, anchor_key=anchor, fingerprint=fingerprint,
            ).first()
            if existing:
                existing.source_text = item.source_text
                existing.source_url = data.source_url
                existing.source_date = data.source_date
                existing.last_seen_at = now
                existing.seen_count = (existing.seen_count or 1) + 1
                if version is not None and existing.version_id is None:
                    existing.version_id = version.id
                duplicates.append({'warning_id': existing.id, 'updated_source': True})
                continue

            row = ReportWarning(
                account_id=account_id, anchor_key=anchor,
                version_id=version.id if version else None,
                source=data.source, report_type=data.report_type,
                period_start=data.period_start, period_end=data.period_end,
                row_code=item.row_code, column_code=item.column_code,
                field_label=item.field_label or item.row_code,
                current_value=current_value, expected_value=expected_value,
                unit=item.unit, source_text=item.source_text,
                source_url=data.source_url, source_date=data.source_date,
                category=item.category, status='open', fingerprint=fingerprint,
                import_batch_id=batch_id, last_seen_at=now, seen_count=1,
            )
            db.add(row)
            db.flush()
            add_source_links(db, account_id, 'warning', f'warning:{row.id}', item.source_links)
            created.append(row.id)
    return {'batch_id': batch_id, 'created': created, 'duplicates': duplicates, 'invalid': invalid}


def list_warnings(db: Session, account_id: int, version_id: int | None = None,
                  anchor: str | None = None, limit: int = 200) -> list[dict]:
    query = db.query(ReportWarning).filter(ReportWarning.account_id == account_id)
    if version_id is not None:
        version = load_version(db, account_id, version_id)
        actual_anchor = anchor_key(version.report_type, version.period_start, version.period_end)
        query = query.filter(ReportWarning.anchor_key == actual_anchor)
    elif anchor:
        query = query.filter(ReportWarning.anchor_key == anchor)
    rows = query.order_by(ReportWarning.id.desc()).limit(limit).all()
    return serialize_warnings(db, account_id, rows)


def decide_warning(db: Session, account_id: int, data, operator: str) -> dict:
    row = load_warning(db, account_id, data.warning_id)
    if warning_decision_fingerprint(row) != data.expected_fingerprint:
        raise BusinessError(code=ErrorCode.TODO_STALE)
    task_key = warning_task_key(row.id)
    revision = current_revision(db, account_id, task_key)
    if revision != data.expected_revision:
        raise BusinessError(code=ErrorCode.TODO_STALE)
    policy = warning_difference_policy(row)
    actual_mandatory = policy["level"]=="must_fix" or (
        row.source=="internal_check" and row.category=="must_fix" and row.status!="resolved")
    if (actual_mandatory and (data.decision in ("explainable","waive") or
            row.source=="internal_check" and data.decision=="resolve")):
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID, data={
            'details': f"差额 {policy.get('difference') or '未知'} 必须修正：{policy['reason']}；"
                       '不能按可解释或豁免处理'})
    if data.explanation_draft_id is not None:
        draft = _load_explanation(db,account_id,data.explanation_draft_id)
        if draft.anchor_key!=row.anchor_key or draft.warning_id!=row.id:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":"说明草稿与实际警告来源不同"})
    payload = {
        'decision': data.decision, 'reason': data.reason,
        'evidence_refs': [ref.model_dump(mode='json') for ref in data.evidence_refs],
        'rule_ids': data.rule_ids,
        'explanation_draft_id': data.explanation_draft_id,
        'decided_at': ((datetime.combine(data.decided_at, datetime.min.time())
                        if data.decided_at else datetime.now()).isoformat()),
    }
    decision_row = append_decision(
        db, account_id, task_key, data.expected_revision, data.expected_fingerprint, payload, operator,
    )
    row.status = 'resolved' if data.decision == 'resolve' else (
        'waived' if data.decision == 'waive' else 'decided')
    if data.decision in CATEGORY_VALUES:
        row.category = data.decision
    db.flush()
    add_source_links(db, account_id, 'warning', f'warning:{row.id}', data.evidence_refs)
    return {'warning': serialize_warning(db, row, payload, decision_row.revision),
            'decision_revision': decision_row.revision}


def serialize_baseline(db: Session, row: ReportBaselineDecision) -> dict:
    return {
        'id': row.id, 'account_id': row.account_id, 'period': row.period,
        'baseline_version_id': row.baseline_version_id, 'baseline_source': row.baseline_source,
        'decision_type': row.decision_type, 'scope': row.scope,
        'difference_items': row.difference_items, 'evidence_refs': row.evidence_refs,
        'status': row.status, 'revision': row.revision, 'supersedes_id': row.supersedes_id,
        'note': row.note, 'operator': row.operator,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'source_links': list_source_links(db, row.account_id, 'baseline', f'baseline:{row.id}'),
    }


def create_baseline(db: Session, account_id: int, data, operator: str) -> dict:
    version = load_version(db, account_id, data.baseline_version_id)
    revision = 1
    if data.supersedes_id is not None:
        old = _load_baseline(db, account_id, data.supersedes_id)
        old_version=load_version(db,account_id,old.baseline_version_id)
        if (old.status!=ReportBaselineStatus.ACTIVE or old.scope!=data.scope or (old_version.report_type,old_version.period_start,old_version.period_end)
                !=(version.report_type,version.period_start,version.period_end)):
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":"旧基准必须为同一报表属期及范围的有效决定"})
        revision = old.revision + 1
        old.status = ReportBaselineStatus.SUPERSEDED
    row = ReportBaselineDecision(
        account_id=account_id, period=version.period_end,
        baseline_version_id=version.id, baseline_source=data.baseline_source,
        decision_type=data.decision_type, scope=data.scope,
        difference_items=data.difference_items, evidence_refs=data.evidence_refs,
        status=ReportBaselineStatus.ACTIVE, revision=revision, supersedes_id=data.supersedes_id,
        note=data.note, operator=operator,
    )
    db.add(row)
    db.flush()
    add_source_links(db, account_id, 'baseline', f'baseline:{row.id}', data.evidence_refs)
    return serialize_baseline(db, row)


def list_baselines(db: Session, account_id: int, period: str | None = None,
                   scope: str | None = None) -> list[dict]:
    query = db.query(ReportBaselineDecision).filter(ReportBaselineDecision.account_id == account_id)
    if period:
        query = query.filter(ReportBaselineDecision.period == period)
    if scope:
        query = query.filter(ReportBaselineDecision.scope.in_((scope, 'all')))
    return [serialize_baseline(db, row) for row in query.order_by(ReportBaselineDecision.id.desc()).all()]


def serialize_explanation(db: Session, row: ReportExplanationDraft) -> dict:
    return {
        'id': row.id, 'account_id': row.account_id, 'anchor_key': row.anchor_key,
        'version_id': row.version_id, 'warning_id': row.warning_id,
        'baseline_decision_id': row.baseline_decision_id, 'target_key': row.target_key,
        'title': row.title, 'body_markdown': row.body_markdown,
        'body_plain': row.body_plain, 'rule_ids': row.rule_ids,
        'status': row.status, 'revision': row.revision,
        'supersedes_id': row.supersedes_id, 'created_by': row.created_by,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'confirmed_at': row.confirmed_at.isoformat() if row.confirmed_at else None,
        'source_links': list_source_links(db, row.account_id, 'explanation', f'explanation:{row.id}'),
    }


def _target_key_for(report: dict, target_key: str, *, warning: ReportWarning | None = None) -> str:
    """校验说明草稿 target_key 能定位到报表行，并归一为 statement:BS-36。

    #34：说明草稿可以只解释一个正常数字，但定位必须真实存在，
    不允许用自由文本或跨表行次冒充。带 warning_id 的虚拟警告行例外。
    """
    text = str(target_key or '').strip()
    if ':' not in text:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '说明草稿 target_key 必须为 报表类型:行次'})
    statement, line = text.split(':', 1)
    if statement not in STATEMENTS:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': f'说明草稿 target_key 的报表类型无效：{statement}'})
    prefix = STATEMENT_PREFIX[statement]
    line = line.strip()
    if line.upper().startswith(f'{prefix}-'):
        line = line[len(prefix) + 1:]
    if not line.isdigit():
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': f'说明草稿 target_key 行次无效：{target_key}'})
    line_no = int(line)
    if (line_no == 0 and warning is not None
            and str(warning.row_code).upper() == f'{prefix}-0'):
        return f'{statement}:{prefix}-0'
    for row in report.get(statement) or []:
        if str(row.get('line_no')) == str(line_no):
            return f'{statement}:{prefix}-{row.get("line_no")}'
    raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                        data={'details': f'说明草稿 target_key 无法定位报表行：{target_key}'})


def _report_for_explanation(db: Session, account_id: int, anchor: str,
                            version_id: int | None) -> dict:
    """取说明草稿所属报表快照；版本与锚点不一致时直接报错。"""
    if version_id is not None:
        version = load_version(db, account_id, version_id)
        bound_anchor = anchor_key(version.report_type, version.period_start,
                                  version.period_end)
        if bound_anchor != anchor:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': '说明草稿 version_id 与报表锚点不一致'})
        return version.snapshot
    report, _version, _resolved, _fingerprint = resolve_report_target(
        db, account_id, anchor=anchor)
    return report


def prepare_explanation(db: Session, account_id: int, data):
    warning = load_warning(db, account_id, data.warning_id) if data.warning_id else None
    baseline = _load_baseline(db, account_id, data.baseline_decision_id) if data.baseline_decision_id else None
    if warning:
        anchor = warning.anchor_key
        version_id = data.version_id if data.version_id is not None else warning.version_id
    elif baseline:
        version = load_version(db, account_id, baseline.baseline_version_id)
        anchor = anchor_key(version.report_type, version.period_start, version.period_end)
        version_id = data.version_id if data.version_id is not None else version.id
    else:
        # #34：仅解释报表行的草稿；锚点必须与实时报表或保存版本一致。
        if data.version_id is not None:
            version = load_version(db, account_id, data.version_id)
            anchor = anchor_key(version.report_type, version.period_start,
                                version.period_end)
            if data.anchor_key and data.anchor_key != anchor:
                raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                    data={'details': '说明草稿 anchor_key 与版本不一致'})
            version_id = version.id
        else:
            if not data.anchor_key:
                raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                    data={'details': '仅解释报表行时必须提供 anchor_key 或 version_id'})
            anchor = data.anchor_key
            version_id = None
    if warning and baseline:
        baseline_version = load_version(db, account_id, baseline.baseline_version_id)
        baseline_anchor = anchor_key(baseline_version.report_type,
                                     baseline_version.period_start,
                                     baseline_version.period_end)
        if baseline_anchor != anchor:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': '说明草稿所挂警告与基准决定不属于同一报表锚点'})
    if data.anchor_key and data.anchor_key != anchor:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '说明草稿 anchor_key 与所挂对象不一致'})

    report = _report_for_explanation(db, account_id, anchor, version_id)
    target_key = _target_key_for(report, data.target_key, warning=warning)

    revision = 1
    old = None
    if data.supersedes_id is not None:
        old = _load_explanation(db, account_id, data.supersedes_id)
        if (old.anchor_key!=anchor or old.target_key!=target_key or old.warning_id!=data.warning_id
                or old.baseline_decision_id!=data.baseline_decision_id or old.status==ReportExplanationStatus.ARCHIVED):
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":"说明修订必须承接同一实际原对象和锚点"})
        revision = old.revision + 1

    return anchor,version_id,target_key,revision,old


def create_explanation(db: Session, account_id: int, data, operator: str) -> dict:
    anchor,version_id,target_key,revision,old=prepare_explanation(db,account_id,data)
    if old is not None and old.status==ReportExplanationStatus.DRAFT:
        old.status=ReportExplanationStatus.ARCHIVED

    row = ReportExplanationDraft(
        account_id=account_id, anchor_key=anchor, version_id=version_id,
        warning_id=data.warning_id, baseline_decision_id=data.baseline_decision_id,
        target_key=target_key, title=data.title,
        body_markdown=data.body_markdown, body_plain=data.body_plain,
        rule_ids=data.rule_ids, status=ReportExplanationStatus.DRAFT, revision=revision,
        supersedes_id=data.supersedes_id, created_by=operator,
    )
    db.add(row)
    db.flush()
    add_source_links(db, account_id, 'explanation', f'explanation:{row.id}', data.source_refs)
    return serialize_explanation(db, row)


def update_explanation(db: Session, account_id: int, explanation_id: int, data) -> dict:
    from uow import begin_immediate
    begin_immediate(db)
    row = _load_explanation(db, account_id, explanation_id)
    if row.status != ReportExplanationStatus.DRAFT:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '只有 draft 状态可编辑；confirmed 后请新增修订'})
    if row.revision != data.expected_revision:
        raise BusinessError(code=ErrorCode.TODO_STALE)
    # 修改标题或任一正文后，先前核对的是另一份文字，不能沿用旧确认。
    changed = False
    for field in ("title", "body_markdown", "body_plain"):
        value = getattr(data, field)
        if value is not None and value != getattr(row, field):
            setattr(row, field, value)
            changed = True
    if changed:
        row.revision += 1
    db.flush()
    return serialize_explanation(db, row)


def require_confirmable_explanation(db: Session, account_id: int, explanation_id: int,
                                     expected_revision: int) -> ReportExplanationDraft:
    """核对选定账本的一份草稿是否仍是用户刚读过的版本，不修改状态。"""
    row = _load_explanation(db, account_id, explanation_id)
    if row.status != ReportExplanationStatus.DRAFT:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '只有 draft 状态可确认'})
    if row.revision != expected_revision:
        raise BusinessError(code=ErrorCode.TODO_STALE)
    return row


def confirm_explanation(db: Session, account_id: int, explanation_id: int,
                        expected_revision: int) -> dict:
    from uow import begin_immediate
    begin_immediate(db)
    row = require_confirmable_explanation(db, account_id, explanation_id, expected_revision)
    row.status = ReportExplanationStatus.CONFIRMED
    row.confirmed_at = datetime.now()
    db.flush()
    return serialize_explanation(db, row)


def archive_explanation(db: Session, account_id: int, explanation_id: int) -> dict:
    row = _load_explanation(db, account_id, explanation_id)
    changed = row.status != ReportExplanationStatus.ARCHIVED
    row.status = ReportExplanationStatus.ARCHIVED
    db.flush()
    return serialize_explanation(db, row) | {"changed":changed}


def list_explanations(db: Session, account_id: int, version_id: int | None = None,
                      anchor: str | None = None, warning_id: int | None = None,
                      target_key: str | None = None) -> list[dict]:
    query = db.query(ReportExplanationDraft).filter(ReportExplanationDraft.account_id == account_id)
    if version_id is not None:
        version = load_version(db, account_id, version_id)
        # 警告按属期共享，说明则跟随固定版本，与报表行下钻的范围一致。
        query = query.filter(
            ReportExplanationDraft.version_id == version.id,
            ReportExplanationDraft.anchor_key == anchor_key(
                version.report_type, version.period_start, version.period_end),
        )
    elif anchor:
        query = query.filter(ReportExplanationDraft.anchor_key == anchor)
    if warning_id is not None:
        query = query.filter(ReportExplanationDraft.warning_id == warning_id)
    if target_key:
        query = query.filter(ReportExplanationDraft.target_key == target_key)
    return [serialize_explanation(db, row) for row in query.order_by(ReportExplanationDraft.id.desc()).all()]


def bind_anchor(db: Session, account_id: int, version_id: int) -> dict:
    version = load_version(db, account_id, version_id)
    anchor = anchor_key(version.report_type, version.period_start, version.period_end)
    warnings = db.query(ReportWarning).filter_by(
        account_id=account_id, anchor_key=anchor, version_id=None, status='open',
    ).all()
    for row in warnings:
        row.version_id = version.id
    drafts = db.query(ReportExplanationDraft).filter_by(
        account_id=account_id, anchor_key=anchor, version_id=None, status=ReportExplanationStatus.DRAFT,
    ).all()
    for row in drafts:
        row.version_id = version.id
    db.flush()
    return {'version_id': version.id, 'anchor_key': anchor,
            'bound_warnings': len(warnings), 'bound_explanations': len(drafts)}
