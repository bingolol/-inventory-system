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
database.set_maintenance_mode(True)
database.Base.metadata.create_all(database.get_engine())
database.set_maintenance_mode(False)
account = client.post('/api/accounts', json={'name': '虚构暂缓重启', 'code': 'todo-restart', 'type': 'company',
    'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city'}, headers=headers)
assert account.status_code == 200, account.text
headers['X-Account-ID'] = str(account.json()['id'])
assert client.post('/api/intakes/upload', files={'file': ('虚构重启.pdf', b'%PDF-fictional-todo-restart', 'application/pdf')}, headers=headers).status_code == 200
task = client.get('/api/business-todos?as_of=2026-10-24', headers=headers).json()['items'][0]
result = client.post('/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
    'expected_fingerprint': task['fingerprint'], 'expected_revision': 0, 'action': 'defer', 'reason': '虚构用户决定重启后仍保留'}, headers=headers)
assert result.status_code == 200, result.text
'''
        second = '''
context = tools.get_connection_context({})
aid = context['accounts'][0]['id']
headers['X-Account-ID'] = str(aid)
tools.set_current_account({'account_id': aid, 'instance_id': identity['instance_id']})
web = client.get('/api/business-todos?as_of=2026-10-24', headers=headers).json()
assert tools.TOOL_HANDLERS['get_business_todos']({'as_of': '2026-10-24'}) == web
assert web['items'][0]['status'] == 'deferred'
assert web['items'][0]['decision']['reason'] == '虚构用户决定重启后仍保留'
assert client.post('/api/auth/register', json={'username': 'fictional-todo-reader', 'password': 'fictional-todo-reader-123',
    'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city'}, headers=headers).status_code == 200
login = client.post('/api/auth/login', json={'username': 'fictional-todo-reader', 'password': 'fictional-todo-reader-123'}, headers=headers)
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
