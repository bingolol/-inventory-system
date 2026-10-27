"""覆盖矩阵：报表行 × 在用科目 × 税种 × 业务场景，逐项给 active/gap，不静默遗漏。"""
from knowledge.report_rows import TEMPLATE_REPORT_ROWS, data_keys
from knowledge.spec import (
    STATUS_ACTIVE, STATUS_CONFLICT, STATUS_DEPRECATED, STATUS_GAP, STATUS_MISSING,
)

TAX_SCOPE_LABELS = {
    'vat': '增值税',
    'surcharge': '附加税',
    'cit': '企业所得税',
    'iit': '工资个人所得税',
}

_ACCOUNT_LABELS = None


def account_labels() -> dict:
    """系统科目表 + 报表引用但未配置的 1402/1411。"""
    global _ACCOUNT_LABELS
    if _ACCOUNT_LABELS is None:
        from finance_integration import CHART_OF_ACCOUNTS
        _ACCOUNT_LABELS = {code: name for code, name, _atype in CHART_OF_ACCOUNTS}
        _ACCOUNT_LABELS.update({'1402': '在产品', '1411': '周转材料'})
    return _ACCOUNT_LABELS


def report_scope_key(report_type, line_no) -> tuple:
    """报表行 scope 键。"""
    return (report_type, str(line_no))


def account_scope_key(account_code) -> str:
    """科目 scope 键。"""
    return str(account_code)


def tax_scope_key(tax_type) -> str:
    """税种 scope 键。"""
    return str(tax_type)


def expected_report_status(report_type, line_no, field_keys) -> str:
    """有 DSL 字段或模板直读键 = 应有 active；两者都空 = 显式 gap。"""
    return STATUS_ACTIVE if data_keys(report_type, line_no, field_keys) else STATUS_GAP


def _index(rows, key_fn) -> dict:
    """按 scope 键建立规则索引，跳过已降级规则。"""
    index = {}
    for row in rows:
        if row.status == STATUS_DEPRECATED:
            continue
        key = key_fn(row.applies_to or {})
        if key:
            index.setdefault(key, []).append(row)
    return index


def _index_report_rules(rows) -> dict:
    """建立报表行规则索引。"""
    def key(applies):
        """报表规则 scope 键。"""
        if applies.get('report_type') and applies.get('line_no') is not None:
            return report_scope_key(applies['report_type'], applies['line_no'])
        return None
    return _index(rows, key)


def _index_account_rules(rows) -> dict:
    """建立科目规则索引。"""
    return _index(rows, lambda applies: (
        account_scope_key(applies['account_code']) if applies.get('account_code') else None))


def _index_tax_rules(rows) -> dict:
    """建立税种规则索引。"""
    return _index(rows, lambda applies: (
        tax_scope_key(applies['tax_type']) if applies.get('tax_type') else None))


def _pick_single(rows):
    """报表/科目 scope 只取一条；同 scope 多条 active 视为冲突。"""
    if not rows:
        return None, False
    active = [row for row in rows if row.status == STATUS_ACTIVE]
    if len(active) > 1:
        return None, True
    return (active[0] if active else rows[0]), False


def _item(scope, row, conflict=False) -> dict:
    """构造单个覆盖项。"""
    if conflict:
        return {**scope, 'status': STATUS_CONFLICT, 'rule_id': None, 'title': '',
                'gap_reason': '同一 scope 存在多条 active 规则，需人工核对来源'}
    if row is None:
        return {**scope, 'status': STATUS_MISSING, 'rule_id': None, 'title': '',
                'gap_reason': '没有 active 规则，也没有显式 gap'}
    return {**scope, 'status': row.status, 'rule_id': row.rule_id,
            'title': row.title, 'gap_reason': row.gap_reason}


def _counts(items) -> dict:
    """统计 active/gap/missing/conflict 数量。"""
    return {
        'total': len(items),
        'active': sum(1 for item in items if item['status'] == STATUS_ACTIVE),
        'gaps': sum(1 for item in items if item['status'] == STATUS_GAP),
        'missing': sum(1 for item in items if item['status'] == STATUS_MISSING),
        'conflicts': sum(1 for item in items if item['status'] == STATUS_CONFLICT),
    }


def _scene_breakdown(rows) -> list[dict]:
    """统计业务场景下的规则数量。"""
    scenes = {}
    for row in rows:
        scene = (row.applies_to or {}).get('business_scene')
        if not scene:
            continue
        entry = scenes.setdefault(scene, {
            'business_scene': scene, 'active': 0, 'gaps': 0, 'rule_ids': [],
        })
        if row.status == STATUS_ACTIVE:
            entry['active'] += 1
        elif row.status == STATUS_GAP:
            entry['gaps'] += 1
        entry['rule_ids'].append(row.rule_id)
    return [scenes[key] for key in sorted(scenes)]


def build_coverage(rows) -> dict:
    """从规则行生成覆盖矩阵；rows 可以是 RuleSpec 或 KnowledgeRule。"""
    report_index = _index_report_rules(rows)
    account_index = _index_account_rules(rows)
    tax_index = _index_tax_rules(rows)

    reports = {}
    for report_type, template_rows in TEMPLATE_REPORT_ROWS.items():
        items = []
        for line_no, name, field_keys in template_rows:
            scope = {
                'report_type': report_type, 'line_no': line_no, 'label': name,
                'expected_status': expected_report_status(report_type, line_no, field_keys),
            }
            matched, conflict = _pick_single(
                report_index.get(report_scope_key(report_type, line_no)))
            items.append(_item(scope, matched, conflict))
        reports[report_type] = {**_counts(items), 'items': items}

    account_items = []
    for code, label in sorted(account_labels().items()):
        matched, conflict = _pick_single(account_index.get(account_scope_key(code)))
        account_items.append(_item({'account_code': code, 'label': label}, matched, conflict))

    tax_items = []
    for tax_type, label in TAX_SCOPE_LABELS.items():
        matched = tax_index.get(tax_scope_key(tax_type)) or []
        active = [row for row in matched if row.status == STATUS_ACTIVE]
        gaps = [row for row in matched if row.status == STATUS_GAP]
        if active:
            status, rule_id, title, gap_reason = (
                STATUS_ACTIVE, active[0].rule_id, active[0].title, '')
        elif gaps:
            status, rule_id, title, gap_reason = (
                STATUS_GAP, gaps[0].rule_id, gaps[0].title, gaps[0].gap_reason)
        else:
            status, rule_id, title, gap_reason = STATUS_MISSING, None, '', ''
        tax_items.append({
            'tax_type': tax_type, 'label': label, 'status': status,
            'rule_id': rule_id, 'title': title, 'gap_reason': gap_reason,
            'active_rules': len(active), 'gap_rules': len(gaps),
            'scenes': _scene_breakdown(matched),
        })

    summary = _counts(
        [item for group in reports.values() for item in group['items']]
        + account_items + tax_items
    )
    return {
        'reports': reports,
        'accounts': {**_counts(account_items), 'items': account_items},
        'taxes': {**_counts(tax_items), 'items': tax_items},
        'business_scenes': {'items': _scene_breakdown(rows)},
        'summary': summary,
    }


def _is_gap_status(status) -> bool:
    """判断是否缺口状态。"""
    return status in (STATUS_GAP, STATUS_MISSING, STATUS_CONFLICT)


def _filter_gap(**filters) -> dict:
    """构造“未找到匹配规则”的 synthetic gap。"""
    present = {key: value for key, value in filters.items() if value is not None}
    return {
        'status': STATUS_MISSING, 'rule_id': None, 'title': '', 'filters': present,
        'gap_reason': f'未找到匹配规则：{present}',
    }


def gaps_for_filters(coverage, report_type=None, line_no=None, account_code=None,
                     tax_type=None, business_scene=None) -> list[dict]:
    """按 API 过滤条件找显式 gap；过滤条件按同一规则的全部字段合取。"""
    report_filters = report_type is not None or line_no is not None
    account_filters = account_code is not None
    tax_filters = tax_type is not None or business_scene is not None
    if sum((report_filters, account_filters, tax_filters)) > 1:
        return [_filter_gap(report_type=report_type, line_no=line_no,
                            account_code=account_code, tax_type=tax_type,
                            business_scene=business_scene)]

    gaps = []
    if report_filters:
        group = coverage['reports'].get(report_type) or {'items': []}
        for item in group['items']:
            if line_no is not None and str(item.get('line_no')) != str(line_no):
                continue
            if _is_gap_status(item['status']):
                gaps.append(item)
    elif account_filters:
        for item in coverage['accounts']['items']:
            if str(item.get('account_code')) == str(account_code) and _is_gap_status(item['status']):
                gaps.append(item)
    elif tax_filters:
        for item in coverage['taxes']['items']:
            if tax_type is not None and item['tax_type'] != tax_type:
                continue
            if business_scene is not None:
                scene = next((entry for entry in item.get('scenes', [])
                              if entry['business_scene'] == business_scene), None)
                if scene is None or not scene['gaps']:
                    continue
                gaps.append({
                    'tax_type': item['tax_type'], 'business_scene': business_scene,
                    'status': STATUS_GAP, 'rule_id': None, 'title': '',
                    'gap_reason': '该业务场景存在显式缺口',
                    'rule_ids': scene['rule_ids'],
                })
            elif item['status'] == STATUS_GAP:
                gaps.append(item)
    if gaps:
        return gaps
    return [_filter_gap(report_type=report_type, line_no=line_no,
                        account_code=account_code, tax_type=tax_type,
                        business_scene=business_scene)]


def gap_items(coverage) -> list[dict]:
    """汇总所有 gap/missing/conflict 项。"""
    items = []
    for group in coverage['reports'].values():
        items.extend(item for item in group['items'] if _is_gap_status(item['status']))
    items.extend(item for item in coverage['accounts']['items']
                 if _is_gap_status(item['status']))
    items.extend(item for item in coverage['taxes']['items']
                 if _is_gap_status(item['status']))
    return items


def _unknown_rule_scopes(rows) -> list[str]:
    """找出指向未知报表行、科目或税种的规则。"""
    problems = []
    expected_reports = {
        report_scope_key(report_type, line_no)
        for report_type, template_rows in TEMPLATE_REPORT_ROWS.items()
        for line_no, _name, _keys in template_rows
    }
    expected_accounts = set(account_labels())
    expected_taxes = set(TAX_SCOPE_LABELS)
    for row in rows:
        if row.status == STATUS_DEPRECATED:
            continue
        applies = row.applies_to or {}
        if row.category == 'report_line':
            key = report_scope_key(applies.get('report_type'), applies.get('line_no'))
            if key not in expected_reports:
                problems.append(f'{row.rule_id} 指向不存在的报表行 {key}')
        elif row.category == 'account':
            if str(applies.get('account_code')) not in expected_accounts:
                problems.append(f'{row.rule_id} 指向不在科目表/报表引用的科目')
        elif row.category == 'tax' and applies.get('tax_type') not in expected_taxes:
            problems.append(f'{row.rule_id} 指向未知税种 {applies.get("tax_type")}')
    return problems


def validate_coverage(rows) -> tuple[dict, list[str]]:
    """seed 后调用：报表行/科目/税种都必须有 active 或显式 gap，且规则不指向未知 scope。"""
    coverage = build_coverage(rows)
    problems = []
    for report_type, group in coverage['reports'].items():
        for item in group['items']:
            if item['expected_status'] == STATUS_ACTIVE and item['status'] != STATUS_ACTIVE:
                problems.append(
                    f'{report_type} 第{item["line_no"]}行应有 active 规则，实际 {item["status"]}')
            if item['expected_status'] == STATUS_GAP and item['status'] not in (STATUS_GAP, STATUS_ACTIVE):
                problems.append(f'{report_type} 第{item["line_no"]}行缺少显式 gap')
    for item in coverage['accounts']['items']:
        if item['status'] not in (STATUS_ACTIVE, STATUS_GAP):
            problems.append(f'科目 {item["account_code"]} 缺少 active 或显式 gap')
    for item in coverage['taxes']['items']:
        if item['status'] not in (STATUS_ACTIVE, STATUS_GAP):
            problems.append(f'税种 {item["tax_type"]} 缺少 active 或显式 gap')
    if coverage['summary']['conflicts']:
        problems.append('存在同一 scope 多条 active 规则')
    problems.extend(_unknown_rule_scopes(rows))
    return coverage, problems
