"""#195 successor: no implicit monthly close from surcharge, and actual journal failure rolls back.

The former private helper force-reclosed and recalculated other taxes. In the
converged workflow those effects belong to explicitly authorized month close.
"""
import pytest
from finance_orchestrator import FinanceOrchestrator
from helpers import make_headers
from models_finance import AccountMove, SurchargeDeclaration
from operation_result import EntityType

HEADERS = make_headers('user')
SURCHARGE_BODY = {'period':'2026-Q2','urban_construction_tax_l1':'15.89',
    'education_surcharge_l1':'6.81','local_education_surcharge_l1':'4.54'}


def _vat(client):
    response = client.post('/api/tax/declare', json={'period':'2026-Q2','taxpayer_type':'small_scale'}, headers=HEADERS)
    assert response.status_code == 200, response.text


class TestSurchargeNoImplicitReclose:
    def test_open_post_does_not_call_close(self, client, db, monkeypatch, fresh_tables):
        _vat(client)
        calls = []
        def forbidden(*args, **kwargs):
            calls.append((args, kwargs))
            raise RuntimeError('不得隐式月结')
        monkeypatch.setattr(FinanceOrchestrator, 'close_period', forbidden)
        response = client.post('/api/tax/surcharge-declaration', json=SURCHARGE_BODY, headers=HEADERS)
        assert response.status_code == 200, response.text
        assert calls == []
        cascade = response.json()['data']['cascade']
        assert cascade == {'period_close_rerun':False,'income_tax_adjusted':0,'requires_explicit_month_close':True}
        assert db.query(AccountMove).filter_by(source_type=EntityType.TAX_SURCHARGE.value).count() == 1
        assert db.query(AccountMove).filter_by(source_type=EntityType.PERIOD_CLOSE.value).count() == 0

    def test_actual_post_failure_rolls_back_declaration_and_partial_voucher(self, client, db, monkeypatch, fresh_tables):
        _vat(client)
        from commands import tax_declaration_commands as commands
        original = commands.post_journal
        def fail_after_real_post(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('合成实际附加凭证失败')
        monkeypatch.setattr(commands, 'post_journal', fail_after_real_post)
        before = db.query(AccountMove).count()
        with pytest.raises(RuntimeError, match='合成实际附加凭证失败'):
            client.post('/api/tax/surcharge-declaration', json=SURCHARGE_BODY, headers=HEADERS)
        db.expire_all()
        assert db.query(SurchargeDeclaration).filter_by(period='2026-Q2').count() == 0
        assert db.query(AccountMove).count() == before
