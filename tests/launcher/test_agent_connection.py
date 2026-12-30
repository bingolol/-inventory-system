"""经临时HTTP账本和真实助手工具验证上下文，不导入真实工作区。"""

import json
from pathlib import Path
import subprocess
import sys
import unittest

# unittest 不加载 tests/conftest.py，进程内导入 backend 顶层模块需自行补路径
_BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from test_support.runtime import OwnedTestWorkspace


SETUP = """
import json, sys
from fastapi.testclient import TestClient
from main import app
import database
from tests.factories import ensure_default_account
from test_support.auth import ensure_test_admin, login_test_mcp_host
database.init_db()
database.set_maintenance_mode(True)
try:
    db = database.SessionLocal()
    ensure_default_account(db, account_id=1, name='sample-a', code='sample-a')
    ensure_default_account(db, account_id=2, name='sample-b', code='sample-b')
    ensure_test_admin(db, account_id=1)
    db.close()
finally:
    database.set_maintenance_mode(False)
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
headers = {'X-Instance-ID': identity['instance_id'], 'X-Operator': 'user', **login_test_mcp_host(client, identity['instance_id'])}
from mcp_server import account_context, tools
"""


class AgentConnectionTests(unittest.TestCase):
    def run_scenario(self, scenario):
        with OwnedTestWorkspace() as runtime:
            root = Path(__file__).resolve().parents[2]
            result = subprocess.run(
                [sys.executable, "-c", SETUP + scenario], cwd=root,
                env={**runtime.environment(),
                     "PYTHONPATH": str(root / "backend"), "PYTHONIOENCODING": "utf-8",
                     "MCP_ACCOUNT_ID": "", "MCP_INSTANCE_ID": ""},
                capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            marker = "RESULT:"
            payloads = [line[len(marker):] for line in result.stdout.splitlines() if line.startswith(marker)]
            self.assertEqual(len(payloads), 1, result.stdout + result.stderr)
            return json.loads(payloads[0])

    def test_agent_does_not_select_first_account_on_startup(self):
        result = self.run_scenario("""
account_context.init_default_account()
try:
    tools.list_products({})
except Exception as error:
    from errors import BusinessError
    assert isinstance(error, BusinessError)
    assert '账本' in str(error)
    payload = {'error_type': type(error).__name__, 'message': str(error)}
else:
    raise AssertionError('助手未选择账本也执行了业务查询')
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertEqual(result["error_type"], "BusinessError")
        self.assertIn("账本", result["message"])

    def test_agent_selects_second_account_with_same_identity_as_software(self):
        result = self.run_scenario("""
context = tools.get_connection_context({})
assert context['identity'] == identity
assert context['current_account'] is None
assert len(context['accounts']) == 2
second = context['accounts'][1]
selected = tools.set_current_account({'account_id': second['id'], 'instance_id': identity['instance_id'], 'ledger_uid': second['ledger_uid']})
assert selected['current_account']['name'] == 'sample-b'
assert selected['identity'] == identity
payload = {
    'identity': context['identity'],
    'current_account_before': context['current_account'],
    'accounts': context['accounts'],
    'selected': selected,
    'products': tools.list_products({})['products'],
}
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertIsNone(result["current_account_before"])
        self.assertEqual([account["name"] for account in result["accounts"]], ["sample-a", "sample-b"])
        self.assertEqual(result["selected"]["current_account"]["name"], "sample-b")
        self.assertEqual(result["selected"]["identity"], result["identity"])
        self.assertEqual(result["products"], [])

    def test_wrong_instance_cannot_switch_selected_account(self):
        result = self.run_scenario("""
context = tools.get_connection_context({})
first, second = context['accounts']
tools.set_current_account({'account_id': second['id'], 'instance_id': identity['instance_id'], 'ledger_uid': second['ledger_uid']})
try:
    tools.set_current_account({'account_id': first['id'], 'instance_id': 'wrong-instance', 'ledger_uid': first['ledger_uid']})
except Exception as error:
    from errors import BusinessError
    assert isinstance(error, BusinessError)
    payload = {'error_type': type(error).__name__}
else:
    raise AssertionError('错误实例被接受')
payload['current_account_id'] = tools.get_connection_context({})['current_account']['id']
payload['second_id'] = second['id']
payload['first_id'] = first['id']
tools.setup_basic_data({'products': [
    {'name': '隔离样例', 'sku': 'SAMPLE-01', 'category': '商品', 'unit': '个',
     'track_inventory': True}]})
payload['selected_count'] = len(tools.list_products({})['products'])
tools.set_current_account({'account_id': first['id'], 'instance_id': identity['instance_id'], 'ledger_uid': first['ledger_uid']})
payload['first_count'] = len(tools.list_products({})['products'])
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertEqual(result["error_type"], "BusinessError")
        self.assertEqual(result["current_account_id"], result["second_id"])
        self.assertNotEqual(result["first_id"], result["second_id"])
        self.assertEqual(result["selected_count"], 1)
        self.assertEqual(result["first_count"], 0)

    def test_mcp_process_requires_initialization_for_master_audit_snapshot(self):
        """共享的磁盘库并不代替每个助手进程安装自己的审计监听。"""
        with OwnedTestWorkspace() as runtime:
            root = Path(__file__).resolve().parents[2]
            environment = {**runtime.environment(), "PYTHONPATH": str(root / "backend")}
            first = subprocess.run([sys.executable, "-c", SETUP], cwd=root, env=environment,
                                   capture_output=True, text=True, encoding="utf-8", timeout=120)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            probe = """
from fastapi.testclient import TestClient
from main import app
from mcp_server import tools
from mcp_server.server import _init_database
from test_support.auth import login_test_mcp_host
from errors import BusinessError
from models import AuditLog
from database import SessionLocal
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
login_test_mcp_host(client, identity['instance_id'])
book = tools.get_connection_context({})['accounts'][0]
tools.set_current_account({'account_id': book['id'], 'instance_id': identity['instance_id'],
                           'ledger_uid': book['ledger_uid']})
args = {'products': [{'name': '独立初始化对照', 'sku': 'INIT-TEST',
                      'category': '商品', 'unit': '个', 'track_inventory': True}]}
try:
    tools.setup_basic_data(args)
except BusinessError as error:
    assert error.code.value == 'RULE_VIOLATION', error
    assert any(item['rule_id'] == 'EFFECT_CARDINALITY' and
               item['field'] == 'audit_logs' and item['detail'] == 'automatic_snapshot'
               for item in error.data['violations']), error.data
else:
    raise AssertionError('未初始化进程缺审计快照仍提交了商品')
assert not tools.list_products({})['products']
# Calling the real initializer, even twice, must install exactly one listener.
_init_database()
_init_database()
tools.setup_basic_data(args)
products = tools.list_products({})['products']
assert len(products) == 1 and products[0]['sku'] == 'INIT-TEST', products
with SessionLocal() as db:
    snapshots = db.query(AuditLog).filter_by(account_id=book['id'],
        entity_type='products', entity_id=products[0]['id'], action='create').all()
    assert len(snapshots) == 1 and snapshots[0].operator == 'ai'
"""
            second = subprocess.run([sys.executable, "-c", probe], cwd=root, env=environment,
                                    capture_output=True, text=True, encoding="utf-8", timeout=120)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)

    def test_missing_account_returns_structured_business_error(self):
        result = self.run_scenario("""
from errors import BusinessError, ErrorCode
try:
    tools.set_current_account({'account_id': 999999, 'instance_id': identity['instance_id']})
except BusinessError as error:
    assert error.code.value == "ACCOUNT_NOT_FOUND"
    assert len(error.data['available_accounts']) == 2
    payload = {'code': error.code.value, 'available_count': len(error.data['available_accounts'])}
else:
    raise AssertionError('不存在的账本未被拒绝')
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertEqual(result["code"], "ACCOUNT_NOT_FOUND")
        self.assertEqual(result["available_count"], 2)

    def test_report_tool_descriptions_and_skill_carry_four_report_rules(self):
        """报表四条规则写进工具描述与技能，助手不是流程必需。"""
        from mcp_server import tools
        names = {'get_report_version', 'save_report_version', 'export_report_version',
                 'declare_report_submission'}
        text = ' '.join(item.get('description', '')
                        for item in tools.TOOL_TEMPLATES if item['name'] in names)
        skill = (Path(__file__).resolve().parents[2] / '.agents' / 'skills' /
                 'finance-agent' / 'SKILL.md').read_text(encoding='utf-8')
        for phrase in ('先读已保存事实', '旧报表不混新账', '草稿标版本', '导出不等于成功'):
            self.assertIn(phrase, text)
            self.assertIn(phrase, skill)
        for state in ('已导出', '已申报', '有回执', '已缴款', '已入账', '已归档'):
            self.assertIn(state, text)
        self.assertIn('不能手工置位', text)
        self.assertIn('助手不是流程必需', skill)

    def test_unselected_account_and_wrong_instance_use_complete_tool_error_protocol(self):
        result = self.run_scenario("""
import asyncio, json
from mcp_server.server import call_tool
account_context.init_default_account()
book = tools.get_connection_context({})['accounts'][0]
codes = []
key_sets = []
for name, arguments, code in [
    ('list_products', {}, 'ACCOUNT_SELECTION_REQUIRED'),
    ('set_current_account', {'account_id': book['id'], 'instance_id': 'wrong-instance', 'ledger_uid': book['ledger_uid']}, 'INSTANCE_MISMATCH'),
    ('set_current_account', {'account_id': book['id'], 'instance_id': identity['instance_id']}, 'LEDGER_IDENTITY_MISMATCH'),
]:
    result = asyncio.run(call_tool(name, arguments))
    assert result.isError, result
    error = json.loads(result.content[0].text)['error']
    assert isinstance(error, dict), error
    assert error['code'] == code, error
    assert set(error) == {'code', 'message', 'action', 'action_data', 'data', 'ai_instruction'}, error
    codes.append(error['code'])
    key_sets.append(sorted(error))
tools.set_current_account({'account_id': book['id'], 'instance_id': identity['instance_id'], 'ledger_uid': book['ledger_uid']})
result = asyncio.run(call_tool('declare_surcharge', {'period': '2026-Q3'}))
assert result.isError
error = json.loads(result.content[0].text)['error']
assert error['code'] == 'TRUTH_SOURCE_FIELD_MISSING', error
assert set(error) == {'code', 'message', 'action', 'action_data', 'data', 'ai_instruction'}, error
payload = {'codes': codes, 'key_sets': key_sets, 'surcharge_code': error['code'], 'surcharge_keys': sorted(error)}
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        expected_keys = ["action", "action_data", "ai_instruction", "code", "data", "message"]
        self.assertEqual(result["codes"], ["ACCOUNT_SELECTION_REQUIRED", "INSTANCE_MISMATCH", "LEDGER_IDENTITY_MISMATCH"])
        self.assertEqual(result["key_sets"], [expected_keys, expected_keys, expected_keys])
        self.assertEqual(result["surcharge_code"], "TRUTH_SOURCE_FIELD_MISSING")
        self.assertEqual(result["surcharge_keys"], expected_keys)


if __name__ == "__main__":
    unittest.main()
