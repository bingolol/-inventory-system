"""项目接口在 AI 能力白名单里的登记形状（#167/#290）。

五端点 canonical=True（bigboss 在 #167 验收后确认开放）：AI 走与前端同一批正式
业务接口，能力发现接口同列。本用例钉住登记要全（漏一条就是 AI 拿不到的能力）、
开放状态不能被顺手改回 False、以及垫付归集入口的防重复过账提示。

#290 增补：无票硬件关联入口要先读候选清单，AI 不得手填垫付单金额或单据号。
"""
from ai_gateway import AI_CAPABILITIES, _match

PROJECT_ENDPOINTS = {
    ('GET', '/api/projects/collectable-advances'),
    ('POST', '/api/projects'),
    ('POST', '/api/projects/issues'),
    ('POST', '/api/projects/cost-entries'),
    ('POST', '/api/projects/cost-entries/{entry_id}/confirm-labor'),
    ('POST', '/api/projects/transfers'),
    ('POST', '/api/projects/transfers/reverse'),
}


def _project_capabilities():
    return {(cap.method, cap.path): cap for cap in AI_CAPABILITIES
            if cap.path.startswith('/api/projects')}


def test_all_project_endpoints_are_registered():
    registered = _project_capabilities()
    assert set(registered) == PROJECT_ENDPOINTS


def test_all_project_endpoints_open_to_ai():
    """canonical=True：项目端点全部放行 AI 通道，入参提示与匹配判据保持可用。"""
    for (method, path), cap in _project_capabilities().items():
        assert cap.canonical is True, f'{method} {path} 的放行状态被改了'
        assert cap.params_hint, f'{method} {path} 缺入参提示，AI 无从照填入参'
        assert _match(method, path) is cap


def test_advance_collection_entry_documents_no_double_posting():
    """垫付归集是这条线最容易记两遍账的入口，提示里必须写清引用垫付单的形状。"""
    cap = _project_capabilities()[('POST', '/api/projects/cost-entries')]
    assert 'personal_advance_id' in cap.params_hint
    assert '垫付' in cap.desc and '不重复过账' in cap.desc


def test_hardware_entry_documents_link_only_and_pending_details():
    """无票硬件入口：提示要写明「只关联、不重复过账」以及说明必填的三件事。"""
    cap = _project_capabilities()[('POST', '/api/projects/cost-entries')]
    assert 'hardware_no_invoice' in cap.params_hint
    assert '明细待核' in cap.desc
    # 必填的三件事都要断：暂称 / 日期暂估 / 明细及票据待核
    # （原来只断前两组，「日期暂估」没有任何断言）
    assert '暂称' in cap.params_hint, cap.params_hint
    assert '日期暂估' in cap.params_hint, cap.params_hint
    assert '明细及票据待核' in cap.params_hint, cap.params_hint
    # 候选清单入口存在且说明「不要手填金额或单据号」
    candidates = _project_capabilities()[('GET', '/api/projects/collectable-advances')]
    assert '不要手填' in candidates.desc


def test_pending_labor_documents_advance_only_and_confirm_gate():
    """待核人工（#293）：提示写明只许关联垫付、确认前禁结转，确认入口依据必填。"""
    cap = _project_capabilities()[('POST', '/api/projects/cost-entries')]
    assert '用工性质待核' in cap.params_hint
    assert '确认前禁结转' in cap.params_hint
    confirm = _project_capabilities()[('POST', '/api/projects/cost-entries/{entry_id}/confirm-labor')]
    assert '不改任何凭证' in confirm.desc
    assert 'labor_evidence_detail' in confirm.params_hint
    transfer = _project_capabilities()[('POST', '/api/projects/transfers')]
    assert '待核' in transfer.desc and 'confirm-labor' in transfer.desc
