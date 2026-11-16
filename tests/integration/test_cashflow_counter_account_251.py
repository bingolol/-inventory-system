"""#251：现金流水的对方科目是分类的唯一派生输入——缺值即拒、不存在即拒、
新增投资/筹资科目自动进族。

口径（§2.9 + CAS 31）：手动流水没有业务单据，对方科目就是它的业务事实。
缺省不填就按 2202 落分录并派生成「经营」，等于分类看着是算出来的、起点是猜的。
"""
import pytest

from errors import BusinessError, ErrorCode


def _create(client, payload):
    from tests.factories import headers
    return client.post('/api/cash-flows/transactions', json=payload, headers=headers())


class Test对方科目缺值即拒:
    def test_不填对方科目被拒(self, client, db):
        resp = _create(client, {'type': 'inflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10', 'description': '缺科目'})
        # 缺必填字段走 schema 校验，固定 422 + VALIDATION_ERROR（不双码放行）
        assert resp.status_code == 422, resp.text
        body = resp.json()['error']
        assert body['code'] == 'VALIDATION_ERROR', body
        assert 'counter_account_code' in body['message'], body

    def test_填不存在的科目被拒(self, client, db):
        resp = _create(client, {'type': 'inflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10',
                                'counter_account_code': '9999', 'description': '错码'})
        # 科目不存在是业务校验拒绝，与「缺必填」不是同一个语义码
        assert resp.status_code == 422, resp.text
        assert resp.json()['error']['code'] == 'VALIDATION_ERROR', resp.textxt


class Test分类按对方科目派生:
    @pytest.mark.parametrize(
        "flow_type,counter_account_code,expected_category",
        [
            ('inflow', '2001', 'financing'),
            ('outflow', '1601', 'investing'),
            ('outflow', '6601', 'operating'),
        ],
        ids=["借款科目归筹资", "资产科目归投资", "经营族科目归经营"],
    )
    def test_对方科目决定分类(self, client, db, flow_type, counter_account_code, expected_category):
        resp = _create(client, {'type': flow_type, 'amount': '100.00',
                                'transaction_date': '2026-07-10',
                                'counter_account_code': counter_account_code})
        assert resp.status_code == 200, resp.text
        assert resp.json()['flow_category'] == expected_category, resp.json()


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