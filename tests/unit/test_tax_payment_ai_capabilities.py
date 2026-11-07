"""缴款登记三写端点在 AI 能力白名单里的登记形状（#287/#288/#289）。

登记/订正/转正 canonical=True（bigboss 确认开放）：AI 走与前端同一批正式
业务接口。本用例钉住登记要全（漏一条 AI 就接不上「登记→核实→转正」链路）、
登记与订正必须带入参提示、转正必须保持无入参设计（金额日期不可被外部指定）。
"""
from ai_gateway import AI_CAPABILITIES, _match

TAX_PAYMENT_WRITE_ENDPOINTS = {
    ('POST', '/api/tax/payment-registrations'),
    ('PATCH', '/api/tax/payment-registrations/{registration_id}'),
    ('POST', '/api/tax/payment-registrations/{registration_id}/convert'),
}


def _tax_payment_capabilities():
    return {(cap.method, cap.path): cap for cap in AI_CAPABILITIES
            if '/payment-registrations' in cap.path}


def test_all_tax_payment_write_endpoints_are_registered():
    registered = _tax_payment_capabilities()
    assert set(registered) == TAX_PAYMENT_WRITE_ENDPOINTS


def test_register_and_update_have_params_hint_convert_has_none():
    """登记/订正要带 params_hint（AI 照填入参）；转正无入参，提示必须为空。

    转正条件全部由登记行事实派生（verified + 同属期申报快照存在；所得税按实缴
    入账 #298，增值税/附加税等额在命令层闸），
    params_hint 非空就意味着存在可被外部指定的金额/日期，属于契约破坏。
    """
    caps = _tax_payment_capabilities()
    assert 'tax_type' in caps[('POST', '/api/tax/payment-registrations')].params_hint
    assert 'payer_name_l1' in caps[
        ('PATCH', '/api/tax/payment-registrations/{registration_id}')].params_hint
    assert caps[
        ('POST', '/api/tax/payment-registrations/{registration_id}/convert')
    ].params_hint == ''


def test_all_tax_payment_write_endpoints_match_gateway():
    for (method, path), cap in _tax_payment_capabilities().items():
        assert cap.canonical is True, f'{method} {path} 的放行状态被改了'
        assert _match(method, path) is cap
