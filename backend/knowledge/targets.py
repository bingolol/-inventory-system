"""知识规则可关联的目标：报表行、科目、税种、业务场景。"""
from knowledge.report_rows import TEMPLATE_REPORT_ROWS

TAX_TYPES = ('vat', 'surcharge', 'cit', 'iit')
BUSINESS_SCENES = ('small_scale', 'general', 'wage', 'export_or_exempt')

_ACCOUNT_LABELS = None


def account_labels() -> dict:
    """系统科目表 + 报表引用但未配置的 1402/1411。"""
    global _ACCOUNT_LABELS
    if _ACCOUNT_LABELS is None:
        from finance_integration import CHART_OF_ACCOUNTS
        _ACCOUNT_LABELS = {code: name for code, name, _atype in CHART_OF_ACCOUNTS}
        _ACCOUNT_LABELS.update({'1402': '在产品', '1411': '周转材料'})
    return _ACCOUNT_LABELS


def report_target_key(report_type: str, line_no: int) -> str:
    """报表行 target_key，如 income_statement:1。"""
    return f'{report_type}:{line_no}'


def expected_targets() -> list[dict]:
    """当前产品实际输出/在用的全部知识规则目标。"""
    targets = []
    for report_type, rows in TEMPLATE_REPORT_ROWS.items():
        for line_no, name, _keys in rows:
            targets.append({
                'target_type': 'report_line',
                'target_key': report_target_key(report_type, line_no),
                'label': f'{report_type} 第{line_no}行 {name}',
            })
    for code, name in sorted(account_labels().items()):
        targets.append({'target_type': 'account', 'target_key': code,
                        'label': f'{code} {name}'})
    for tax_type in TAX_TYPES:
        targets.append({'target_type': 'tax_type', 'target_key': tax_type,
                        'label': tax_type})
    for scene in BUSINESS_SCENES:
        targets.append({'target_type': 'business_scene', 'target_key': scene,
                        'label': scene})
    return targets


def expected_target_map() -> dict:
    """目标键到目标信息的映射。"""
    return {(item['target_type'], item['target_key']): item for item in expected_targets()}


def validate_target(target_type: str, target_key: str) -> None:
    """目标必须存在；不存在直接报错，不静默写入孤儿规则。"""
    valid = {
        'report_line': {key for (kind, key) in expected_target_map() if kind == 'report_line'},
        'account': {key for (kind, key) in expected_target_map() if kind == 'account'},
        'tax_type': set(TAX_TYPES),
        'business_scene': set(BUSINESS_SCENES),
    }
    if target_type not in valid:
        raise ValueError(f'未知 target_type: {target_type}')
    if target_key not in valid[target_type]:
        raise ValueError(f'未知 {target_type} target_key: {target_key}')
