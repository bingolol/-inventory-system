"""#374 / #368 枚举契约：/api/enums 的真实载荷必须满足前端解码器的判据。

前端 `readResource.decodeEnumsEnvelope` 的规则是「有值集的域，标签键必须落在值集内，
否则整包判失败（键集漂移）」。这条规则只有在后端真实载荷满足时才是可用的防线；
如果后端某天给出落在值集之外的标签键，前端会整包报错——那时要修的是后端，
不是放宽前端判据。本用例把这条跨语言契约钉在真实载荷上，而不是 mock。

同时钉缴款域与知识域不合并：缴款域 `income_tax`、知识域 `cit` 各在自己的域里，
两域并表会让知识规则库的 target_key 全部失去归属。
"""
from __future__ import annotations

import enums


def _payload():
    """与 backend/main.py 的 GET /api/enums 返回同一份构造。"""
    return {"values": enums.ALL_ENUMS, "labels": enums.ENUM_LABELS}


def test_payload_has_values_and_labels_objects():
    payload = _payload()
    assert isinstance(payload["values"], dict) and payload["values"]
    assert isinstance(payload["labels"], dict)


def test_label_keys_never_fall_outside_their_value_set():
    """前端按这条判「键集漂移」并整包落 error；后端载荷必须满足，否则是后端要修。"""
    payload = _payload()
    offenders = []
    for domain, values in payload["values"].items():
        if isinstance(values, dict):
            continue
        labels = payload["labels"].get(domain)
        if not labels:
            continue
        offenders.extend(
            (domain, key) for key in labels if key not in values
        )
    assert not offenders, f"标签键落在值集之外（前端会整包判失败）：{offenders}"


def test_label_only_domains_are_preserved_not_dropped():
    """只有标签没有值集的纯文案域（如 intake_business_kind）仍然下发。

    前端解码器对这类域原样保留（界面按取值取中文），不参与漂移判定；
    如果后端把它们删了，界面会回落显示内部编码。
    """
    payload = _payload()
    label_only = set(payload["labels"]) - set(payload["values"])
    assert label_only, "纯文案域全部消失，前端解码器的保留分支已成死代码"
    assert "intake_business_kind" in label_only


def test_payment_tax_type_domain_matches_backend_truth():
    """缴款域取值与标签都来自 PaymentTaxType，前端选项键集与之逐项一致。"""
    payload = _payload()
    assert tuple(payload["values"]["payment_tax_type"]) == tuple(enums.PAYMENT_TAX_TYPE_VALUES)
    assert payload["labels"]["payment_tax_type"] == enums.PAYMENT_TAX_TYPE_LABELS
    assert set(payload["labels"]["payment_tax_type"]) == set(enums.PAYMENT_TAX_TYPE_VALUES)


def test_payment_and_knowledge_tax_domains_stay_separate():
    """缴款域 income_tax 与知识域 cit 不合并：合并会让知识规则 target_key 失去归属。"""
    payload = _payload()
    payment = set(payload["values"]["payment_tax_type"])
    knowledge = set(payload["values"]["knowledge_tax_type"])
    assert "income_tax" in payment and "income_tax" not in knowledge
    assert "cit" in knowledge and "cit" not in payment


def test_knowledge_target_type_domain_matches_spec():
    from knowledge.spec import TARGET_TYPES
    payload = _payload()
    assert tuple(payload["values"]["knowledge_target_type"]) == tuple(TARGET_TYPES)
    assert payload["labels"]["knowledge_target_type"] == enums.KNOWLEDGE_TARGET_TYPE_LABELS
    assert set(payload["labels"]["knowledge_target_type"]) == set(TARGET_TYPES)


def test_labor_confirmation_choices_use_confirmed_domain_without_pending():
    from enums import LABOR_ENGAGEMENT_CONFIRMED_VALUES, LaborEngagement
    assert _payload()["values"]["labor_engagement_confirmed"] == LABOR_ENGAGEMENT_CONFIRMED_VALUES
    assert LaborEngagement.PENDING not in _payload()["values"]["labor_engagement_confirmed"]
