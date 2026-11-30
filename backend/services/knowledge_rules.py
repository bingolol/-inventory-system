"""知识规则只读服务：版本解析、目标查询、覆盖矩阵与消费方元数据。"""
from __future__ import annotations

from datetime import date

from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode, legal_values_text
from knowledge.coverage import build_coverage, gap_items, pending_rule_items
from knowledge.resolver import (
    RuleVersionConflict, in_scope, load_records, matches_version_query,
    resolve_rule, resolve_target,
)
from knowledge.spec import DOMAINS, SCOPES, STATUSES, TARGET_TYPES
from models_knowledge import KnowledgeRuleGap
from schemas.knowledge_rules import RuleOut

RULE_PENDING = {
    'id': 'RULE-PENDING', 'requested_ids': [], 'title': '规则待补充',
    'source': '', 'source_clause': '', 'effective_period': '', 'status': 'missing',
    'gap_reason': '', 'conditions': {}, 'targets': [], 'version': None,
    'document_no': '', 'url': '', 'review_date': '',
}


def _learning_card_text(card) -> str:
    """学习卡的检索文本；只拼接已有字段，不补写内容。"""
    if not isinstance(card, dict):
        return ''
    parts = []
    for key in ('definition', 'judge_points', 'impact'):
        value = card.get(key)
        if isinstance(value, str):
            parts.append(value)
    errors = card.get('common_errors')
    if isinstance(errors, str):
        parts.append(errors)
    elif isinstance(errors, (list, tuple)):
        parts.extend(str(item) for item in errors)
    return ' '.join(parts)


def _primary(record):
    """取唯一主来源；多条主来源按冲突处理。"""
    primaries = [source for source in record.sources if source.is_primary]
    if len(primaries) > 1:
        raise BusinessError(
            code=ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT,
            data={'details': f'{record.rule.rule_id} v{record.rule.version} 有多条主来源'},
        )
    return primaries[0] if primaries else None


def rule_to_dict(record) -> dict:
    """规则版本 + 来源 + 关联目标的只读响应；主来源唯一性先检查。"""
    _primary(record)
    return RuleOut.model_validate(record.rule).model_dump()


def _gap_rule(rule_id: str, as_of, reason: str) -> dict:
    """构造规则待补充/无生效版本的响应。"""
    return {
        'rule_id': rule_id, 'version': None, 'domain': None, 'scope': None,
        'account_id': None, 'title': '规则待补充', 'body': '', 'conditions': {},
        'effective_from': None, 'effective_to': None,
        'effective_period': f'目标期末 {as_of}' if as_of else '',
        'status': 'gap', 'verification_status': 'pending', 'verification_note': reason,
        'examples': [], 'common_errors': [], 'learning_card': None,
        'sources': [], 'primary_source': None,
        'links': [], 'targets': [], 'gap_reason': reason,
    }


def _check_as_of(as_of: str | None) -> str | None:
    """校验目标期末格式。"""
    if as_of is None:
        return None
    try:
        return date.fromisoformat(str(as_of)).isoformat()
    except ValueError:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'as_of 必须是 YYYY-MM-DD'})


def _check_account_id(account_id: int | None) -> int | None:
    """校验账本 ID；None 表示只看 global。"""
    if account_id is None:
        return None
    if not isinstance(account_id, int) or account_id <= 0:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'account_id 必须是正整数'})
    return account_id


def _validate_filters(domain, scope, status, target_type, target_key,
                      version) -> None:
    """校验规则过滤参数。"""
    if domain is not None and domain not in DOMAINS:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': f'规则领域“{domain}”不合法，合法值：{legal_values_text(DOMAINS)}'})
    if scope is not None and scope not in SCOPES:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': f'适用范围“{scope}”不合法，合法值：{legal_values_text(SCOPES)}'})
    if status is not None and status not in STATUSES:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': f'规则状态“{status}”不合法，合法值：{legal_values_text(STATUSES)}'})
    if target_type is not None and target_type not in TARGET_TYPES:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': f'目标类型“{target_type}”不合法，合法值：{legal_values_text(TARGET_TYPES)}'})
    if target_type is not None and not target_key:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'target_key 不能为空'})
    if version is not None and version <= 0:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'version 必须是正整数'})


def get_rule(db: Session, rule_id: str, *, as_of=None, account_id=None,
             version=None) -> dict:
    """按 rule_id 解析版本；无生效版本返回显式 gap，完全不存在返回 404。

    指定 version 时同样校验账本范围；显式 as_of 时校验生效期。
    """
    as_of = _check_as_of(as_of)
    account_id = _check_account_id(account_id)
    records = load_records(db)
    try:
        record = resolve_rule(records, rule_id, as_of=as_of, account_id=account_id,
                              version=version)
    except RuleVersionConflict as exc:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT,
                            data={'details': str(exc)}) from exc
    if record is None:
        if version is not None:
            raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_NOT_FOUND,
                                data={'rule_id': rule_id, 'version': version})
        if any(item.rule.rule_id == rule_id for item in records):
            return _gap_rule(rule_id, as_of, '目标期末没有生效规则版本')
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_NOT_FOUND,
                            data={'rule_id': rule_id})
    _primary(record)
    data = rule_to_dict(record)
    if record.rule.verification_status != 'verified':
        data['gap_reason'] = record.rule.verification_note or '规则待核实'
    return data


def list_rules(db: Session, *, rule_id=None, domain=None, scope=None, status=None,
               target_type=None, target_key=None, q=None, as_of=None,
               account_id=None, version=None) -> dict:
    """按规则/领域/目标过滤；普通解析只返回目标期末可解析的版本。

    按 version 浏览同样校验账本范围，显式 as_of 时校验生效期；
    按 status 浏览只做账本隔离，不做期末解析。
    """
    as_of = _check_as_of(as_of)
    account_id = _check_account_id(account_id)
    _validate_filters(domain, scope, status, target_type, target_key, version)
    records = load_records(db)
    browse = version is not None or status is not None
    try:
        if browse:
            selected = [
                record for record in records
                if (not rule_id or record.rule.rule_id == rule_id)
                and (not status or record.rule.status == status)
                and (not target_type or any(
                    link.target_type == target_type and link.target_key == target_key
                    for link in record.links))
                and (matches_version_query(record.rule, version, as_of=as_of,
                                           account_id=account_id)
                     if version is not None
                     else in_scope(record.rule, account_id))
            ]
        elif target_type:
            selected = resolve_target(records, target_type, target_key, as_of=as_of,
                                      account_id=account_id)
        elif rule_id:
            record = resolve_rule(records, rule_id, as_of=as_of, account_id=account_id,
                                  version=version)
            selected = [record] if record else []
        else:
            selected = []
            for rid in sorted({record.rule.rule_id for record in records}):
                record = resolve_rule(records, rid, as_of=as_of, account_id=account_id,
                                      version=version)
                if record:
                    selected.append(record)
    except RuleVersionConflict as exc:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT,
                            data={'details': str(exc)}) from exc

    items = []
    for record in selected:
        rule = record.rule
        if rule_id and rule.rule_id != rule_id:
            continue
        if domain and rule.domain != domain:
            continue
        if scope and rule.scope != scope:
            continue
        if status and rule.status != status:
            continue
        if q and q.lower() not in (
                f'{rule.rule_id} {rule.title} {rule.body} '
                f'{_learning_card_text(rule.learning_card)}').lower():
            continue
        items.append(rule_to_dict(record))
    items.sort(key=lambda item: (item['rule_id'], item['version'] or 0))
    gaps = []
    if not items and target_type:
        report = coverage(db, as_of=as_of, account_id=account_id)
        groups = (report['reports'].values() if target_type == 'report_line'
                  else [report['accounts'], report['taxes'], report['business_scenes'],
                        report['transaction_scenes']])
        for group in groups:
            for item in group.get('items', []):
                if (item['target_type'] == target_type
                        and item['target_key'] == target_key
                        and item['status'] != 'active'):
                    gaps = [item]
                    break
            if gaps:
                break
    if not items and not gaps:
        gaps = [_gap_rule(rule_id or '<filter>', as_of,
                          f'未找到匹配规则：{target_type}:{target_key}')]
    return {'items': items, 'total': len(items), 'gaps': gaps}


def coverage(db: Session, *, as_of=None, account_id=None) -> dict:
    """返回覆盖矩阵；as_of 决定使用的规则版本。"""
    as_of = _check_as_of(as_of)
    account_id = _check_account_id(account_id)
    return build_coverage(load_records(db), db.query(KnowledgeRuleGap).all(),
                          as_of=as_of, account_id=account_id)


def gaps(db: Session, *, as_of=None, account_id=None) -> dict:
    """返回非 active 覆盖项，并单独列出 active 目标下的 pending 规则。"""
    report = coverage(db, as_of=as_of, account_id=account_id)
    items = gap_items(report)
    return {
        'items': items,
        'total': len(items),
        'summary': report['summary'],
        'pending_rule_items': pending_rule_items(report),
    }


def describe_rule_refs(db: Session, rule_ids, *, as_of=None,
                       account_id=None) -> list[dict]:
    """给 #29/#38 的规则元数据；缺失/待核实统一显示“规则待补充”。"""
    as_of = _check_as_of(as_of)
    account_id = _check_account_id(account_id)
    ids = []
    for rule_id in rule_ids or []:
        rule_id = str(rule_id).strip()
        if rule_id and rule_id not in ids:
            ids.append(rule_id)
    if not ids:
        return [dict(RULE_PENDING)]

    records = load_records(db)
    refs = []
    missing = []
    for rule_id in ids:
        try:
            record = resolve_rule(records, rule_id, as_of=as_of, account_id=account_id)
        except RuleVersionConflict as exc:
            raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT,
                                data={'details': str(exc)}) from exc
        if record is None:
            missing.append(rule_id)
            continue
        primary = _primary(record)
        if record.rule.verification_status != 'verified' or primary is None:
            refs.append({
                'id': rule_id, 'title': '规则待补充',
                'source': primary.title if primary else '',
                'source_clause': primary.excerpt if primary else '',
                'effective_period': f'{record.rule.effective_from} 至 '
                                    f'{record.rule.effective_to or "今"}',
                'status': 'pending', 'gap_reason': record.rule.verification_note,
                'conditions': record.rule.conditions or {},
                'targets': [{'target_type': link.target_type,
                             'target_key': link.target_key} for link in record.links],
                'version': record.rule.version,
                'document_no': primary.document_no if primary else '',
                'url': primary.url if primary else '',
                'review_date': primary.review_date if primary else '',
            })
            continue
        refs.append({
            'id': rule_id, 'title': record.rule.title,
            'source': f'{primary.title}；{primary.excerpt}',
            'source_clause': primary.excerpt,
            'effective_period': f'{record.rule.effective_from} 至 '
                                f'{record.rule.effective_to or "今"}',
            'status': record.rule.status, 'gap_reason': '',
            'conditions': record.rule.conditions or {},
            'targets': [{'target_type': link.target_type,
                         'target_key': link.target_key} for link in record.links],
            'version': record.rule.version,
            'document_no': primary.document_no,
            'url': primary.url,
            'review_date': primary.review_date,
        })
    if missing:
        pending = dict(RULE_PENDING)
        pending['requested_ids'] = missing
        refs.append(pending)
    return refs or [dict(RULE_PENDING)]
