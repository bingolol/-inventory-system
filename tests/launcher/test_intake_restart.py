"""两个真实应用进程依次读取同一隔离工作区，验证确认事实不靠进程缓存。"""
from pathlib import Path
import subprocess
import sys
import unittest
from test_support.runtime import OwnedTestWorkspace


class IntakeRestartTests(unittest.TestCase):
    def test_facts_survive_process_exit_and_new_process(self):
        root = Path(__file__).resolve().parents[2]
        with OwnedTestWorkspace() as runtime:
            environment = {**runtime.environment(), 'PYTHONPATH': str(root / 'backend')}
            first = '''
from fastapi.testclient import TestClient
from main import app
import database
from tests.factories import ensure_default_account
from test_support.auth import ensure_test_admin, login_test_mcp_host
database.init_db()
database.set_maintenance_mode(True)
try:
    db = database.SessionLocal()
    ensure_default_account(db, account_id=1, name='虚构重启测试', code='restart')
    ensure_test_admin(db, account_id=1)
    db.close()
finally:
    database.set_maintenance_mode(False)
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
headers = {'X-Instance-ID': identity['instance_id'], 'X-Operator': 'user', **login_test_mcp_host(client, identity['instance_id'])}
from mcp_server import tools
book = tools.get_connection_context({})['accounts'][0]
headers.update({'X-Account-ID': str(book['id']), 'X-Ledger-UID': book['ledger_uid']})
response = client.post('/api/intakes/upload', files={'file': ('restart.pdf', b'%PDF-fictional-restart', 'application/pdf')}, headers=headers)
assert response.status_code == 200, response.text
intake_id = response.json()['id']
response = client.patch(f'/api/intakes/{intake_id}/business/facts', json={'expected_revision': 0, 'changes': {'business_kind': 'purchase', 'advancer_name': '虚构已确认垫付人'}}, headers=headers)
assert response.status_code == 200, response.text
'''
            # 通过公开HTTP重读，并经助手读取同一事实；新进程没有第一个进程的内存。
            second = '''
from fastapi.testclient import TestClient
from main import app
from mcp_server.server import _init_database
from mcp_server import tools
from test_support.auth import login_test_mcp_host
_init_database()
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
authorization = login_test_mcp_host(client, identity['instance_id'])
context = tools.get_connection_context({})
book = context['accounts'][0]
aid = book['id']
tools.set_current_account({'account_id': aid, 'instance_id': context['identity']['instance_id'], 'ledger_uid': book['ledger_uid']})
headers = {'X-Instance-ID': identity['instance_id'], 'X-Account-ID': str(aid), 'X-Ledger-UID': book['ledger_uid'], 'X-Operator': 'user', **authorization}
intake_id = client.get('/api/intakes', headers=headers).json()['items'][0]['id']
web = client.get(f'/api/intakes/{intake_id}/business', headers=headers).json()
assistant = tools.TOOL_HANDLERS['get_intake_business']({'intake_id': intake_id})
assert web['facts']['advancer_name'] == '虚构已确认垫付人'
assert assistant['facts'] == web['facts']
assert web['revision'] == 1
assert web['status'] == 'draft'
assert not client.get('/api/invoices', headers=headers).json()['items']
'''
            for source in (first, second):
                result = subprocess.run([sys.executable, '-c', source], cwd=root,
                                        env=environment, capture_output=True, text=True,
                                        encoding='utf-8', timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
