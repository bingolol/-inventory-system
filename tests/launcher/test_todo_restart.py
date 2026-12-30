"""真实进程退出后，以公开接口重读隔离库中的暂缓决定。"""
from pathlib import Path
import subprocess
import sys
import unittest
from test_support.runtime import OwnedTestWorkspace


class TodoRestartTests(unittest.TestCase):
    def test_deferral_survives_process_restart_without_posting(self):
        root = Path(__file__).resolve().parents[2]
        common = '''
from fastapi.testclient import TestClient
from main import app
from mcp_server import tools
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
headers = {'X-Instance-ID': identity['instance_id'], 'X-Operator': 'user'}
'''
        first = '''
import database
from tests.factories import ensure_default_account
from test_support.auth import ensure_test_admin, test_auth_headers
database.set_maintenance_mode(True)
database.Base.metadata.create_all(database.get_engine())
try:
    db = database.SessionLocal()
    ensure_default_account(db, account_id=1, name='虚构暂缓重启', code='todo-restart')
    ensure_test_admin(db, account_id=1)
    db.close()
finally:
    database.set_maintenance_mode(False)
book = tools.get_connection_context({})['accounts'][0]
headers.update({'X-Account-ID': str(book['id']), 'X-Ledger-UID': book['ledger_uid']})
headers.update(test_auth_headers())
assert client.post('/api/intakes/upload', files={'file': ('虚构重启.pdf', b'%PDF-fictional-todo-restart', 'application/pdf')}, headers=headers).status_code == 200
task = client.get('/api/business-todos?as_of=2026-10-24', headers=headers).json()['items'][0]
result = client.post('/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
    'expected_fingerprint': task['fingerprint'], 'expected_revision': 0, 'action': 'defer', 'reason': '虚构用户决定重启后仍保留'}, headers=headers)
assert result.status_code == 200, result.text
'''
        second = '''
from test_support.auth import test_auth_headers
context = tools.get_connection_context({})
book = context['accounts'][0]
aid = book['id']
headers.update({'X-Account-ID': str(aid), 'X-Ledger-UID': book['ledger_uid']})
headers.update(test_auth_headers())
tools.set_current_account({'account_id': aid, 'instance_id': identity['instance_id'], 'ledger_uid': book['ledger_uid']})
web = client.get('/api/business-todos?as_of=2026-10-24', headers=headers).json()
assert tools.TOOL_HANDLERS['get_business_todos']({'as_of': '2026-10-24'}) == web
assert web['items'][0]['status'] == 'deferred'
assert web['items'][0]['decision']['reason'] == '虚构用户决定重启后仍保留'
# 重启后登录仍然可用：用第一个进程建的测试管理员口令重新签发令牌
login = client.post('/api/auth/login', json={'username': 'test-admin', 'password': 'test-admin-pass-1'}, headers=headers)
assert login.status_code == 200, login.text
headers['Authorization'] = 'Bearer ' + login.json()['access_token']
assert tools.TOOL_HANDLERS['list_journal_entries']({})['entries'] == []
'''
        with OwnedTestWorkspace() as runtime:
            for source in (first, second):
                result = subprocess.run([sys.executable, '-c', common + source], cwd=root,
                    env={**runtime.environment(), 'PYTHONPATH': str(root / 'backend')},
                    capture_output=True, text=True, encoding='utf-8', timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
