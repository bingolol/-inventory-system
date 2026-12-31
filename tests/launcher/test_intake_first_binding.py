"""Real HTTP and process restart for an intake's first evidence binding."""
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
import json
import runpy
import sqlite3
import sys
import uuid

import httpx
from pypdf import PdfWriter

from test_support.runtime import OwnedTestWorkspace

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def _service(runtime):
    # The pytest bootstrap also imports backend/scripts; load the known project
    # launcher by filename, leaving the test process's module search path unchanged.
    original_path = sys.path[:]
    try:
        launcher = runpy.run_path(str(ROOT / 'scripts' / 'run_isolated_browser_tests.py'))
    finally:
        sys.path[:] = original_path
    identity = launcher['build_identity'](ROOT, runtime.root)
    port = launcher['reserve_port']()
    endpoint = f'http://127.0.0.1:{port}'
    log = runtime.root / f'service-{port}.log'
    process = launcher['start_child']([sys.executable, '-m', 'uvicorn', 'main:app',
                           '--host', '127.0.0.1', '--port', str(port),
                           '--timeout-keep-alive', str(75)],
                          ROOT / 'backend', runtime.environment(), log)
    try:
        launcher['wait_for_identity'](process, endpoint, {'identity': identity, 'run_id': runtime.run_id}, log)
        with httpx.Client(base_url=endpoint + '/api/', timeout=30, trust_env=False,
                          headers={'X-Instance-ID': identity['instance_id'], 'X-Operator': 'user'}) as client:
            yield client
    finally:
        launcher['stop_child'](process)


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _login(client, credentials, *, register=False):
    body = dict(credentials)
    if register:
        body.update(taxpayer_type='small_scale', urban_tax_rate_tier='city')
    result = _ok(client.post('auth/register' if register else 'auth/login', json=body))
    client.headers['Authorization'] = 'Bearer ' + result['access_token']


def _scope(client, aid):
    book = next(book for book in _ok(client.get('accounts')) if book['id'] == aid)
    return {'X-Account-ID': str(aid), 'X-Ledger-UID': book['ledger_uid'],
            'X-Ledger-Revision': str(book['lifecycle_revision']),
            'X-Ledger-Grant': book['membership_generation']}


def _account(client, name):
    created = _ok(client.post('accounts', json={
        'name': name, 'code': 't-' + uuid.uuid4().hex[:9], 'type': 'company',
        'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city',
        'employee_count': 1, 'total_assets': 0,
    }))
    return created['id']


def _upload(client, scope, title):
    writer = PdfWriter()
    writer.add_blank_page(300, 400)
    writer.add_metadata({'/Title': title})
    output = BytesIO()
    writer.write(output)
    original = output.getvalue()
    response = _ok(client.post('intakes/upload', headers=scope,
                              files={'file': ('synthetic.pdf', original, 'application/pdf')}))
    return response['id'], original


def _draft(client, scope, item):
    return _ok(client.get(f'intakes/{item}/business', headers=scope))


def _save(client, scope, item, revision, changes):
    return client.patch(f'intakes/{item}/business/facts', headers=scope,
                        json={'expected_revision': revision, 'changes': changes})


def _error(response, code, status):
    assert response.status_code == status, response.text
    assert response.json()['error']['code'] == code, response.text


def _facts_snapshot(runtime):
    # Only the known test-owned SQLite file, opened read-only after the server exits.
    with closing(sqlite3.connect((runtime.root / 'inventory.db').as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT id, intake_id, revision, facts FROM intake_businesses ORDER BY id').fetchall()
        extractions = db.execute('SELECT id, intake_id FROM invoice_intake_extractions ORDER BY id').fetchall()
        audits = db.execute("SELECT entity_id, COUNT(*) FROM operation_logs WHERE operation='confirm_facts' "
                            'GROUP BY entity_id ORDER BY entity_id').fetchall()
        counts = tuple(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                       for table in ('invoices', 'purchase_orders', 'account_moves', 'personal_advances'))
    return ({intake: (row, rev, json.loads(facts)) for row, intake, rev, facts in rows},
            {intake: row for row, intake in extractions}, dict(audits), counts)


def test_first_binding_is_authorized_once_and_survives_restart():
    credentials = {'username': 'qa-' + uuid.uuid4().hex[:8], 'password': 'Qa-intake-' + uuid.uuid4().hex}
    first_facts = {'business_kind': 'purchase', 'advancer_name': '合成人员甲'}
    second_facts = {'business_kind': 'purchase'}
    with OwnedTestWorkspace() as runtime:
        with _service(runtime) as client:
            _login(client, credentials, register=True)
            a, b = _account(client, '合成账甲'), _account(client, '合成账乙')
            scope_a, scope_b = _scope(client, a), _scope(client, b)
            first, pdf_a = _upload(client, scope_a, '合成原件甲')
            second, pdf_b = _upload(client, scope_a, '合成原件乙')
            other, pdf_other = _upload(client, scope_b, '合成原件丙')
            assert len({first, second, other}) == 3
            assert _draft(client, scope_a, first)['revision'] == 0
            # A different source identifier is not an allowed editable fact.
            assert _save(client, scope_a, first, 0, {'intake_id': second}).status_code == 422
            f = _ok(_save(client, scope_a, first, 0, first_facts))
            s = _ok(_save(client, scope_a, second, 0, second_facts))
            assert (f['intake_id'], f['revision'], f['facts'], f['status']) == (first, 1, first_facts, 'draft')
            assert (s['intake_id'], s['revision'], s['facts']) == (second, 1, second_facts)
            assert _draft(client, scope_a, first) == f
            _error(_save(client, scope_a, first, 0, {'description': '不应保存'}), 'INTAKE_FACTS_STALE', 409)
            assert _save(client, scope_a, first, 1, {'intake_id': second}).status_code == 422
            _error(client.get(f'intakes/{first}/business', headers=scope_b), 'INTAKE_NOT_FOUND', 404)
            _error(_save(client, scope_b, first, 1, {'description': '不应串账'}), 'INTAKE_NOT_FOUND', 404)
            _error(_save(client, scope_a, other, 0, first_facts), 'INTAKE_NOT_FOUND', 404)
            assert _draft(client, scope_b, other)['revision'] == 0
            assert _draft(client, scope_a, first) == f
            assert _draft(client, scope_a, second) == s
            # Re-extraction uses the existing authorized binding, never assigns a new id.
            _ok(client.post(f'intakes/{first}/extract', headers=scope_a))
            for source, scope, expected in ((first, scope_a, pdf_a), (second, scope_a, pdf_b), (other, scope_b, pdf_other)):
                response = client.get(f'intakes/{source}/file', headers=scope)
                assert response.status_code == 200 and response.content == expected
        initial_rows, original_extractions, audits, financial = _facts_snapshot(runtime)
        assert set(initial_rows) == {first, second}
        assert set(original_extractions) == {first, second, other}
        assert audits == {first: 1, second: 1}
        assert financial == (0, 0, 0, 0)

        # Different process and a newly authenticated session, same owned test data.
        with _service(runtime) as client:
            _login(client, credentials)
            scope_a, scope_b = _scope(client, a), _scope(client, b)
            assert _draft(client, scope_a, first) == f
            assert _draft(client, scope_a, second) == s
            assert _draft(client, scope_b, other)['revision'] == 0
            _error(_save(client, scope_a, first, 0, {'description': '过期请求'}), 'INTAKE_FACTS_STALE', 409)
            updated = _ok(_save(client, scope_a, first, 1, {'description': '合成补充说明'}))
            assert (updated['intake_id'], updated['revision'], updated['facts']) == (
                first, 2, {**first_facts, 'description': '合成补充说明'})
            assert _draft(client, scope_a, first) == updated
            assert _draft(client, scope_a, second) == s
        rows, extractions, audits, financial = _facts_snapshot(runtime)
        assert set(rows) == {first, second}
        assert rows[first] == (initial_rows[first][0], 2, updated['facts'])
        assert rows[second] == initial_rows[second]
        assert extractions == original_extractions
        assert audits == {first: 2, second: 1}
        assert financial == (0, 0, 0, 0)
