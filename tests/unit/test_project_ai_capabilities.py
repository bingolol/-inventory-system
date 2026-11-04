"""#167 项目写接口在 AI 能力白名单里的登记形状。

条目登记在册但 canonical=False（只记录不放行）：#183 决定项目新端点暂不开放给 AI
写通道，开放与否由 bigboss 在验收通过后单独确认。本用例钉住两件事：
登记要全（漏一条就是 AI 拿不到的能力），放行状态不能被顺手改成 True。
"""
from ai_gateway import AI_CAPABILITIES, _match

PROJECT_WRITE_ENDPOINTS = {
    ('POST', '/api/projects'),
    ('POST', '/api/projects/issues'),
    ('POST', '/api/projects/cost-entries'),
    ('POST', '/api/projects/transfers'),
    ('POST', '/api/projects/transfers/reverse'),
}


def _project_capabilities():
    return {(cap.method, cap.path): cap for cap in AI_CAPABILITIES
            if cap.path.startswith('/api/projects')}


def test_all_project_write_endpoints_are_registered():
    registered = _project_capabilities()
    assert set(registered) == PROJECT_WRITE_ENDPOINTS


def test_registered_but_not_opened_to_ai_writes():
    """canonical=False：白名单里查得到，但 _match 命中也不放行（放行需 bigboss 确认）。"""
    for (method, path), cap in _project_capabilities().items():
        assert cap.canonical is False, f'{method} {path} 的放行状态被改了'
        assert cap.params_hint, f'{method} {path} 缺入参提示，AI 无从照填入参'
        assert _match(method, path) is cap


def test_advance_collection_entry_documents_no_double_posting():
    """垫付归集是这条线最容易记两遍账的入口，提示里必须写清引用垫付单的形状。"""
    cap = _project_capabilities()[('POST', '/api/projects/cost-entries')]
    assert 'personal_advance_id' in cap.params_hint
    assert '垫付' in cap.desc and '不重复过账' in cap.desc
