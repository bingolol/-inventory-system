"""经临时HTTP账本和真实助手工具验证上下文，不导入真实工作区。"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from test_support.runtime import OwnedTestWorkspace


SETUP = """
from fastapi.testclient import TestClient
from main import app
import database
database.set_maintenance_mode(True)
database.Base.metadata.create_all(database.get_engine())
database.set_maintenance_mode(False)
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
headers = {'X-Instance-ID': identity['instance_id'], 'X-Operator': 'user'}
for code in ('sample-a', 'sample-b'):
    response = client.post('/api/accounts', json={'name': code, 'code': code, 'type': 'company'}, headers=headers)
    assert response.status_code == 200, response.text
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
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_agent_does_not_select_first_account_on_startup(self):
        self.run_scenario("""
account_context.init_default_account()
try:
    tools.list_products({})
except Exception as error:
    from errors import BusinessError
    assert isinstance(error, BusinessError)
    assert '账本' in str(error)
else:
    raise AssertionError('助手未选择账本也执行了业务查询')
""")

    def test_agent_selects_second_account_with_same_identity_as_software(self):
        self.run_scenario("""
context = tools.get_connection_context({})
assert context['identity'] == identity
assert context['current_account'] is None
assert len(context['accounts']) == 2
second = context['accounts'][1]
selected = tools.set_current_account({'account_id': second['id'], 'instance_id': identity['instance_id']})
assert selected['current_account']['name'] == 'sample-b'
assert selected['identity'] == identity
assert tools.list_products({}) is not None
""")

    def test_wrong_instance_cannot_switch_selected_account(self):
        self.run_scenario("""
context = tools.get_connection_context({})
first, second = context['accounts']
tools.set_current_account({'account_id': second['id'], 'instance_id': identity['instance_id']})
try:
    tools.set_current_account({'account_id': first['id'], 'instance_id': 'wrong-instance'})
except Exception as error:
    from errors import BusinessError
    assert isinstance(error, BusinessError)
else:
    raise AssertionError('错误实例被接受')
assert tools.get_connection_context({})['current_account']['id'] == second['id']
tools.setup_basic_data({'products': [{'name': '隔离样例', 'sku': 'SAMPLE-01'}]})
selected_products = tools.list_products({})['products']
assert len(selected_products) == 1
tools.set_current_account({'account_id': first['id'], 'instance_id': identity['instance_id']})
assert tools.list_products({})['products'] == []
""")

    def test_missing_account_returns_structured_business_error(self):
        self.run_scenario("""
from errors import BusinessError, ErrorCode
try:
    tools.set_current_account({'account_id': 999999, 'instance_id': identity['instance_id']})
except BusinessError as error:
    assert error.code.value == "ACCOUNT_NOT_FOUND"
    assert len(error.data['available_accounts']) == 2
else:
    raise AssertionError('不存在的账本未被拒绝')
""")

    def test_unselected_account_and_wrong_instance_use_complete_tool_error_protocol(self):
        self.run_scenario("""
import asyncio, json
from mcp_server.server import call_tool
account_context.init_default_account()
for name, arguments, code in [
    ('list_products', {}, 'ACCOUNT_SELECTION_REQUIRED'),
    ('set_current_account', {'account_id': 1, 'instance_id': 'wrong-instance'}, 'INSTANCE_MISMATCH'),
]:
    result = asyncio.run(call_tool(name, arguments))
    assert result.isError, result
    error = json.loads(result.content[0].text)['error']
    assert isinstance(error, dict), error
    assert error['code'] == code, error
    assert set(error) == {'code', 'message', 'action', 'action_data', 'data', 'ai_instruction'}, error
tools.set_current_account({'account_id': 1, 'instance_id': identity['instance_id']})
result = asyncio.run(call_tool('declare_surcharge', {'period': '2026-Q3'}))
assert result.isError
error = json.loads(result.content[0].text)['error']
assert error['code'] == 'VALIDATION_ERROR', error
assert set(error) == {'code', 'message', 'action', 'action_data', 'data', 'ai_instruction'}, error
""")


if __name__ == "__main__":
    unittest.main()
