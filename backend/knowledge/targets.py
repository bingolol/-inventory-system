"""知识规则可关联的目标：报表行、科目、税种、业务场景、交易场景。"""
from __future__ import annotations

from account_codes import APPENDIX_UNSEEDED_LABELS, RETIRED_ACCOUNT_CODES
from enums import KNOWLEDGE_TAX_TYPE_VALUES
from knowledge.report_rows import TEMPLATE_REPORT_ROWS
from operation_result import EntityType

# 税种目标值集唯一出处 backend/enums.py 的 KnowledgeTaxType，经 /api/enums 下发
# knowledge_tax_type；与缴款域 PaymentTaxType 是两个维度，不合并。
TAX_TYPES = KNOWLEDGE_TAX_TYPE_VALUES
BUSINESS_SCENES = ('small_scale', 'general', 'wage', 'export_or_exempt')
# 交易场景与 business_scene（纳税人类）是不同维度，不合并、不重命名。
TRANSACTION_SCENES = (
    ('sales', '销售'),
    ('purchase', '采购'),
    ('sales_return', '退货'),
    ('discount', '折扣'),
    ('wage', '工资'),
    (EntityType.FIXED_ASSET.value, '固定资产'),
    ('intangible_asset', '无形资产'),
    (EntityType.EXPENSE.value, '费用'),
    (EntityType.PERSONAL_ADVANCE.value, '个人垫付'),
    ('asset_impairment', '资产减值'),
    ('non_operating', '营业外'),
    ('deemed_sale', '视同销售'),
    ('bank_reconciliation', '银行对账'),
    ('long_term_prepaid', '长期待摊'),
    ('reports', '报表'),
)
TRANSACTION_SCENE_LABELS = dict(TRANSACTION_SCENES)

# 已退役的科目编号：编号被让给别的科目或彻底停用后，历史规则版本仍要能校验自己的
# 关联目标（#164 账套编号改造：4101 盈余公积迁至附录编号 3101）。编号登记在
# account_codes.RETIRED_ACCOUNT_CODES；只进关联校验集，不进期望覆盖集——现役报表期
# 不为已停用编号造覆盖要求。
RETIRED_ACCOUNT_TARGET_KEYS = frozenset(RETIRED_ACCOUNT_CODES)

_ACCOUNT_LABELS = None


def account_labels() -> dict:
    """系统科目表 + 报表引用但未配置的 1411。"""
    global _ACCOUNT_LABELS
    if _ACCOUNT_LABELS is None:
        from finance_integration import CHART_OF_ACCOUNTS
        _ACCOUNT_LABELS = {code: name for code, name, _atype in CHART_OF_ACCOUNTS}
        # 1411 周转材料：附录有此科目、本账套未配置，但资产负债表「存货-周转材料」
        # 其中项仍引用它，留作期望目标逼规则库保持显式缺口。
        # 在产品不再是缺口：附录体系没有「在产品」总账科目，由 4001 生产成本的期末
        # 借方余额反映（附录原文：本科目期末借方余额反映小企业尚未加工完成的在产品成本）。
        _ACCOUNT_LABELS.update(APPENDIX_UNSEEDED_LABELS)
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
    for key, label in TRANSACTION_SCENES:
        targets.append({'target_type': 'transaction_scene', 'target_key': key,
                        'label': f'{key} {label}'})
    return targets


def expected_target_map() -> dict:
    """目标键到目标信息的映射。"""
    return {(item['target_type'], item['target_key']): item for item in expected_targets()}


def validate_target(target_type: str, target_key: str) -> None:
    """目标必须存在；不存在直接报错，不静默写入孤儿规则。"""
    valid = {
        'report_line': {key for (kind, key) in expected_target_map() if kind == 'report_line'},
        'account': {key for (kind, key) in expected_target_map() if kind == 'account'}
                   | RETIRED_ACCOUNT_TARGET_KEYS,
        'tax_type': set(TAX_TYPES),
        'business_scene': set(BUSINESS_SCENES),
        'transaction_scene': set(TRANSACTION_SCENE_LABELS),
    }
    if target_type not in valid:
        raise ValueError(f'未知 target_type: {target_type}')
    if target_key not in valid[target_type]:
        raise ValueError(f'未知 {target_type} target_key: {target_key}')
