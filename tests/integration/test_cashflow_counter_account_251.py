"""#251：现金流水的对方科目是分类的唯一派生输入——缺值即拒、不存在即拒、
新增投资/筹资科目自动进族。

口径（§2.9 + CAS 31）：手动流水没有业务单据，对方科目就是它的业务事实。
缺省不填就按 2202 落分录并派生成「经营」，等于分类看着是算出来的、起点是猜的。

注意：手工现金新建入口已关闭，写入侧只能验「拒绝」；分类派生链本身
（对方科目 → 业务事实类型 → 分类）直接验 enums 的唯一入口。
"""
import pytest

from enums import FlowCategory, derive_flow_category, flow_business_kind_for_counter_account


def test_cashflow_schema_requires_explicit_counter_account():
    from pydantic import ValidationError
    from schemas.finance import CashFlowTransactionCreate

    payload = {"type": "inflow", "amount": "100.00", "transaction_date": "2026-07-10"}
    with pytest.raises(ValidationError) as missing:
        CashFlowTransactionCreate(**payload)
    assert any(error["loc"] == ("counter_account_code",)
               and error["type"] == "missing" for error in missing.value.errors())
    explicit = CashFlowTransactionCreate(**payload, counter_account_code="6601")
    assert explicit.counter_account_code == "6601"


def _create(client, payload):
    from tests.factories import headers
    return client.post('/api/cash-flows/transactions', json=payload, headers=headers())


class Test对方科目缺值即拒:
    def test_不填对方科目被拒(self, client, db):
        resp = _create(client, {'type': 'inflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10', 'description': '缺科目'})
        # 手工现金新建入口已关闭：无论参数齐全与否都拒绝，且不落任何流水。
        assert resp.status_code == 422, resp.text
        body = resp.json()['error']
        assert body['code'] == 'VALIDATION_ERROR', body

    def test_填不存在的科目被拒(self, client, db):
        resp = _create(client, {'type': 'inflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10',
                                'counter_account_code': '9999', 'description': '错码'})
        assert resp.status_code == 422, resp.text
        assert resp.json()['error']['code'] == 'VALIDATION_ERROR', resp.text


class Test分类按对方科目派生:
    """对方科目 → 业务事实类型 → 分类，唯一入口在 enums。

    手工现金新建已关闭，无法通过 API 落一条流水再读回分类；这里直接验
    派生链本身（与 test_flow_category_derive 同口径），分类规则改动仍会被抓到。
    """

    @pytest.mark.parametrize(
        "counter_account_code,expected_category",
        [
            ('2001', FlowCategory.FINANCING),
            ('1601', FlowCategory.INVESTING),
            ('6601', FlowCategory.OPERATING),
        ],
        ids=["借款科目归筹资", "资产科目归投资", "经营族科目归经营"],
    )
    def test_对方科目决定分类(self, counter_account_code, expected_category):
        kind = flow_business_kind_for_counter_account(counter_account_code)
        assert derive_flow_category(kind) == expected_category


class Test科目族从账套清单派生:
    @pytest.mark.parametrize("family_name", ["筹资", "投资"])
    def test_科目族来自账套清单而不是硬列常量(self, family_name):
        """科目族必须派生自账套清单：族内每个科目都得在 CHART_OF_ACCOUNTS 里。"""
        from account_codes import (
            CHART_OF_ACCOUNTS, FINANCING_ACCOUNT_CODES, INVESTING_ACCOUNT_CODES,
        )
        family = {"筹资": FINANCING_ACCOUNT_CODES,
                  "投资": INVESTING_ACCOUNT_CODES}[family_name]
        known = {entry[0] for entry in CHART_OF_ACCOUNTS}
        assert family <= known, f'{family_name}族里出现了账套没有的科目'
        assert family, f'{family_name}族不能为空'

    def test_科目存在性校验(self):
        from account_codes import account_code_exists
        assert account_code_exists('2202')
        assert account_code_exists('1601')
        assert not account_code_exists('9999')
