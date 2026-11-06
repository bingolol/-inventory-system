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
        assert resp.status_code in (400, 422), resp.text
        body = resp.text
        assert 'counter_account_code' in body or '对方科目' in body, body

    def test_填不存在的科目被拒(self, client, db):
        resp = _create(client, {'type': 'inflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10',
                                'counter_account_code': '9999', 'description': '错码'})
        assert resp.status_code in (400, 422), resp.text
        assert '9999' in resp.text or '对方科目' in resp.text, resp.text


class Test分类按对方科目派生:
    def test_借款科目归筹资(self, client, db):
        resp = _create(client, {'type': 'inflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10',
                                'counter_account_code': '2001'})
        assert resp.status_code == 200, resp.text
        assert resp.json()['flow_category'] == 'financing', resp.json()

    def test_资产科目归投资(self, client, db):
        resp = _create(client, {'type': 'outflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10',
                                'counter_account_code': '1601'})
        assert resp.status_code == 200, resp.text
        assert resp.json()['flow_category'] == 'investing', resp.json()

    def test_经营族科目归经营(self, client, db):
        resp = _create(client, {'type': 'outflow', 'amount': '100.00',
                                'transaction_date': '2026-07-10',
                                'counter_account_code': '6601'})
        assert resp.status_code == 200, resp.text
        assert resp.json()['flow_category'] == 'operating', resp.json()


class Test科目族从账套清单派生:
    def test_筹资族来自账套清单而不是硬列常量(self):
        from account_codes import CHART_OF_ACCOUNTS, FINANCING_ACCOUNT_CODES
        known = {entry[0] for entry in CHART_OF_ACCOUNTS}
        assert FINANCING_ACCOUNT_CODES <= known, '筹资族里出现了账套没有的科目'
        assert FINANCING_ACCOUNT_CODES, '筹资族不能为空'

    def test_投资族来自账套清单而不是硬列常量(self):
        from account_codes import CHART_OF_ACCOUNTS, INVESTING_ACCOUNT_CODES
        known = {entry[0] for entry in CHART_OF_ACCOUNTS}
        assert INVESTING_ACCOUNT_CODES <= known, '投资族里出现了账套没有的科目'
        assert INVESTING_ACCOUNT_CODES, '投资族不能为空'

    def test_科目存在性校验(self):
        from account_codes import account_code_exists
        assert account_code_exists('2202')
        assert account_code_exists('1601')
        assert not account_code_exists('9999')