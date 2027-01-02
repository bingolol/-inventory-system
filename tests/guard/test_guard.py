"""护栏自测（#47）：每条规则坏/好合成样例 + 真实目录扫描 + 白名单行为。

坏样例注入后必须报红，好样例必须全绿；真实目录上 error 规则 0 未豁免违规。
"""
from __future__ import annotations

import ast
import importlib.util
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.guard import allowlist, rules, rules_data_trust
from tests.guard.allowlist import CLEANUP_ENTRIES, CleanupEntry, acknowledged, apply_allowlist

REPO_ROOT = Path(__file__).resolve().parents[2]

# 每条规则：坏样例（文件名, 源码）× 好样例；文件名决定命中哪个范围/检测器。
SAMPLES: dict[str, tuple[list[tuple[str, str]], list[tuple[str, str]]]] = {
    "G-01": (
        [
            ("tests/integration/test_demo.py", "def test_demo():\n    print('调试')\n    assert 1 + 1 == 2\n"),
            ("tests/unit/test_demo.py", "def test_demo():\n    print('调试', file=sys.stderr)\n    assert 1 + 1 == 2\n"),
        ],
        [("tests/integration/test_demo.py", "def test_demo(capsys):\n    assert capsys.readouterr().out == ''\n")],
    ),
    "G-02": (
        [
            ("tests/unit/test_demo.py", "import time\n\ndef test_demo():\n    time.sleep(1)\n    assert True is not None\n"),
            ("tests/unit/test_demo.py", "from time import sleep\n\ndef test_demo():\n    sleep(0)\n    assert True is not None\n"),
        ],
        [("tests/unit/test_demo.py", "def test_demo():\n    assert 1 + 1 == 2\n")],
    ),
    "G-03": (
        [
            ("tests/unit/test_demo.py", "def test_demo():\n    assert True\n"),
            ("tests/unit/test_demo.py", "def test_demo():\n    pass\n"),
            ("tests/unit/test_demo.py", 'def test_demo():\n    """只有文档字符串"""\n'),
            # 条件分支内的断言可能永不执行（#120 H-5 空转形态）
            ("tests/unit/test_demo.py",
             'def test_demo(db):\n    rows = db.query().all()\n    if rows:\n        assert rows[0].name\n'),
            ("tests/unit/test_demo.py",
             'def test_demo(db):\n    rows = db.query().all()\n    if rows:\n        if rows[0].name:\n            assert rows[0].value > 0\n'),
        ],
        [
            ("tests/unit/test_demo.py", "def test_demo():\n    assert 1 + 1 == 2\n"),
            # 显式跳过的用例不要求断言，避免把 skip 误判为空测试。
            ("tests/unit/test_demo.py", 'import pytest\n\n@pytest.mark.skip(reason="等 #50")\ndef test_demo():\n    """待实现"""\n'),
            # For/While 体内的 assert 是合法参数化写法，每轮都会执行，不在拦截范围。
            ("tests/unit/test_demo.py",
             'def test_demo():\n    for case in [(1, 2), (2, 4)]:\n        assert case[0] * 2 == case[1]\n'),
            # 前置条件用显式 assert 表达（修复 H-5 的正确姿势）
            ("tests/unit/test_demo.py",
             'def test_demo(db):\n    rows = db.query().all()\n    assert rows, "应存在数据"\n    assert rows[0].name\n'),
        ],
    ),
    "G-04": (
        [
            ("tests/unit/test_demo.py", "def test_demo():\n    try:\n        int('x')\n    except ValueError:\n        pass\n    assert True is not None\n"),
            ("tests/unit/test_demo.py", "import contextlib\n\ndef test_demo():\n    with contextlib.suppress(Exception):\n        int('x')\n    assert True is not None\n"),
            ("tests/unit/test_demo.py", "import contextlib\n\ndef test_demo():\n    with contextlib.suppress((Exception,)):\n        int('x')\n    assert True is not None\n"),
        ],
        [
            (
                "tests/unit/test_demo.py",
                "def test_demo():\n    try:\n        int('x')\n    except ValueError as error:\n    "
                "    raise AssertionError('不应到这里') from error\n",
            ),
            ("tests/unit/test_demo.py", "import contextlib\n\ndef test_demo():\n    with contextlib.suppress(OSError):\n        int('x')\n    assert True is not None\n"),
        ],
    ),
    "G-05": (
        [
            ("tests/unit/test_demo.py", "import pytest\n\n@pytest.mark.skip\ndef test_demo():\n    assert True is not None\n"),
            ("tests/unit/test_demo.py", "import pytest\n\n@pytest.mark.xfail\ndef test_demo():\n    raise AssertionError()\n"),
            ("tests/unit/test_demo.py", "import pytest\n\n@pytest.mark.skipif(True)\ndef test_demo():\n    assert True is not None\n"),
            ("tests/unit/test_demo.py", "import pytest\n\ndef test_demo():\n    pytest.skip()\n"),
            ("frontend/tests/e2e/demo.spec.js", "test('x', () => {\n  test.skip();\n});\n"),
            ("frontend/tests/e2e/demo.spec.js", "test.fixme('无说明');\n".replace("('无说明')", "()")),
            ("frontend/tests/e2e/demo.spec.js", "test('x', () => {\n  test.skip(isReady);\n});\n"),
        ],
        [
            (
                "tests/unit/test_demo.py",
                'import pytest\n\n@pytest.mark.skip(reason="等 #48 修复")\ndef test_demo():\n    assert True is not None\n',
            ),
            (
                "tests/unit/test_demo.py",
                'import pytest\n\n@pytest.mark.skip("等 #48 修复")\ndef test_demo():\n    assert True is not None\n',
            ),
            ("tests/unit/test_demo.py", "import pytest\n\ndef test_demo():\n    pytest.skip('未实现')\n"),
            ("tests/unit/test_demo.py", "import pytest\n\ndef test_demo():\n    pytest.skip(reason='未实现')\n"),
            ("frontend/tests/e2e/demo.spec.js", "test('x', () => {\n  test.skip(true, '等环境就绪');\n});\n"),
            ("frontend/tests/e2e/demo.spec.js", "test('x', () => {\n  test.skip(isReady, '等环境就绪');\n});\n"),
        ],
    ),
    "G-06": (
        [
            ("tests/launcher/test_demo.py", "def test_demo(runtime):\n    runtime.run()\n"),
            ("tests/integration/test_demo.py", "def test_demo(client):\n    client.get('/api/health')\n"),
        ],
        [
            ("tests/integration/test_demo.py", "def test_demo(client):\n    assert client.get('/api/health').status_code == 200\n"),
            (
                "tests/launcher/test_demo.py",
                "import unittest\n\nclass Demo(unittest.TestCase):\n"
                "    def test_demo(self):\n        self.assertEqual(1 + 1, 2)\n",
            ),
        ],
    ),
    "G-08": (
        [
            (
                "frontend/tests/e2e/demo.spec.js",
                "test('x', async ({ page }) => {\n  await page.waitForTimeout(500);\n});\n",
            ),
            (
                "frontend/tests/e2e/demo.spec.js",
                "test('x', async () => {\n  await new Promise(resolve => setTimeout(resolve, 300));\n});\n",
            ),
            (
                "frontend/tests/e2e/demo.spec.js",
                "test('x', async () => {\n  await new Promise(resolve => window.setTimeout(resolve, 300));\n});\n",
            ),
            # 简单别名：直接赋值 setTimeout 后按别名调用，同样属于固定等待。
            (
                "frontend/tests/e2e/demo.spec.js",
                "test('x', async () => {\n  const st = setTimeout;\n"
                "  await new Promise(resolve => st(resolve, 300));\n});\n",
            ),
        ],
        [
            (
                "frontend/tests/e2e/demo.spec.js",
                "test('x', async ({ page }) => {\n  await page.waitForSelector('.row');\n"
                "  await page.waitForResponse(res => res.url().includes('/api/x'));\n});\n",
            ),
            # test.setTimeout 是用例总时长上限，不是固定等待。
            (
                "frontend/tests/e2e/demo.spec.js",
                "test('x', async ({ page }) => {\n  test.setTimeout(120000);\n"
                "  await page.waitForSelector('.row');\n});\n",
            ),
        ],
    ),
    "G-10": (
        [
            ("backend/crud/demo.py", "def query(db, T):\n    return db.query(T).filter(T.parent_id == None).all()\n"),
            ("backend/services/demo.py", "def check(value):\n    if value != None:\n        return value\n    return None\n"),
        ],
        [
            ("backend/crud/demo.py", "def query(db, T):\n    return db.query(T).filter(T.parent_id.is_(None)).all()\n"),
            ("backend/services/demo.py", "def check(value):\n    if value is not None:\n        return value\n    return None\n"),
        ],
    ),
    "G-11": (
        [
            ("backend/services/demo.py", "def load():\n    try:\n        return 1\n    except:\n        return None\n"),
        ],
        [("backend/services/demo.py", "def load():\n    try:\n        return 1\n    except ValueError:\n        return None\n")],
    ),
    "G-12": (
        [
            ("backend/services/demo.py", "def run(code):\n    return eval(code)\n"),
            ("backend/services/demo.py", "def run(code):\n    exec(code)\n"),
            ("backend/services/demo.py", "import os\n\ndef run(cmd):\n    os.system(cmd)\n"),
            ("backend/services/demo.py", "import subprocess\n\ndef run(cmd):\n    subprocess.run(cmd, shell=True)\n"),
        ],
        [("backend/services/demo.py", "import ast\n\ndef parse(text):\n    return ast.literal_eval(text)\n")],
    ),
    "G-13": (
        [
            (
                "backend/crud/demo.py",
                "from sqlalchemy import text\n\n"
                "def query(session, name):\n"
                "    return session.execute(text(f\"select * from t where n = '{name}'\"))\n",
            ),
            ("backend/crud/demo.py", "def query(cursor, table):\n    cursor.execute(f'select * from {table}')\n"),
        ],
        [
            (
                "backend/crud/demo.py",
                "from sqlalchemy import text\n\ndef query(session):\n    return session.execute(text('select 1'))\n",
            ),
        ],
    ),
    "G-14": (
        [
            ("backend/routers/demo.py", "def handle():\n    print('debug')\n    return {}\n"),
            ("backend/crud/demo.py", "def save(row):\n    print(row)\n    return row\n"),
            ("backend/engine_ledger.py", "def post(entry):\n    print(entry)\n    return entry\n"),
        ],
        [("backend/routers/demo.py", "import logging\n\ndef handle():\n    logging.info('debug')\n    return {}\n")],
    ),
    "G-15": (
        [
            (
                "backend/commands/demo.py",
                "from datetime import datetime\n\ndef save(engine):\n    engine.inbound(move_date=datetime.now())\n",
            ),
            (
                "backend/routers/demo.py",
                "from datetime import date\n\ndef handle(ref_date):\n    effective_date = ref_date or date.today()\n    return effective_date\n",
            ),
            (
                "backend/routers/demo.py",
                "from datetime import date\n\ndef handle():\n    profile = EntityProfile(effective_date=date.today())\n    return profile\n",
            ),
            (
                "backend/commands/demo.py",
                "from datetime import datetime\n\ndef payload():\n    return {'date': datetime.now().isoformat()}\n",
            ),
        ],
        [
            (
                "backend/commands/demo.py",
                "from datetime import datetime\n\ndef save(engine, move_date):\n    engine.inbound(move_date=move_date)\n",
            ),
            (
                "backend/routers/demo.py",
                "def handle(ref_date):\n    effective_date = ref_date\n    return effective_date\n",
            ),
            # 审计时间不是业务日期，允许取当前时间。
            (
                "backend/commands/demo.py",
                "from datetime import datetime\n\ndef touch(row):\n    row.updated_at = datetime.now()\n",
            ),
            (
                "backend/commands/demo.py",
                "def payload(business_date):\n    return {'date': business_date}\n",
            ),
        ],
    ),
    "G-16": (
        [
            ("backend/crud/finance/demo.py", "from decimal import Decimal\n\ndef amount(x):\n    return Decimal(float(x))\n"),
            ("backend/crud/finance/demo.py", "from decimal import Decimal\n\ndef amount():\n    return Decimal(0.1)\n"),
            ("backend/reports/demo.py", "def total(x):\n    return x * 0.13\n"),
            ("backend/reports/demo.py", "def acc(total, x):\n    total += 0.01\n    return total\n"),
        ],
        [
            ("backend/crud/finance/demo.py", "from decimal import Decimal\n\ndef amount(x):\n    return Decimal(str(x))\n"),
            # JSON 输出层 float() 序列化允许。
            ("backend/crud/finance/demo.py", "def to_json(x):\n    return float(x)\n"),
            (
                "backend/reports/demo.py",
                "from decimal import Decimal, ROUND_HALF_UP\n\ndef total(x):\n"
                "    return (x * Decimal('0.13')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)\n",
            ),
        ],
    ),
    "G-18": (
        [
            ("frontend/src/api/demo.js", "export function load() {\n  console.log('debug');\n}\n"),
            ("frontend/src/api/demo.js", "function stop() {\n  debugger;\n}\n"),
        ],
        [("frontend/src/api/demo.js", "export function load() {\n  return fetch('/api');\n}\n")],
    ),
    "G-19": (
        [
            ("frontend/src/components/Demo.vue", "export default {\n  methods: {\n    set(el) {\n      this.$el.innerHTML = el;\n    },\n  },\n};\n"),
            ("frontend/src/components/Demo.vue", '<template><div v-html="raw"></div></template>\n'),
        ],
        [("frontend/src/components/Demo.vue", "<template><div>{{ raw }}</div></template>\n")],
    ),
    "G-20": (
        [
            ("frontend/tests/e2e/debug-row.spec.js", "test('x', () => {\n  expect(1).toBe(1);\n});\n"),
        ],
        [("frontend/tests/e2e/demo.spec.js", "test('x', () => {\n  expect(1).toBe(1);\n});\n")],
    ),
    "G-09": (
        [
            ("frontend/tests/unit/demo.test.js", "test('x', () => {\n  console.log('debug');\n});\n"),
            ("frontend/tests/e2e/demo.spec.js", "test('x', () => {\n  debugger;\n});\n"),
        ],
        [
            ("frontend/tests/unit/demo.test.js", "test('x', () => {\n  expect(1).toBe(1);\n});\n"),
            # console 捕获器白名单，不触发 G-09。
            ("frontend/tests/e2e/consoleErrors.spec.js", "console.log('diagnostic');\n"),
        ],
    ),
    "G-21": (
        [
            ("frontend/tests/unit/demo.test.js", "test('x', () => {\n  console.error('debug');\n});\n"),
            ("frontend/tests/e2e/demo.spec.js", "test('x', () => {\n  console.warn('debug');\n});\n"),
            ("frontend/tests/unit/demo.test.js", "test('x', () => {\n  console.assert(true, 'debug');\n});\n"),
            ("frontend/tests/unit/demo.test.js", "test('x', () => {\n  console.table([{ a: 1 }]);\n});\n"),
        ],
        [
            # console 捕获器白名单，不触发 G-21。
            ("frontend/tests/e2e/consoleErrors.spec.js", "console.error('diagnostic');\n"),
            ("frontend/tests/e2e/accountingGuide.spec.js", "console.warn('diagnostic');\n"),
        ],
    ),
    "G-26": (
        [
            (
                "backend/engine_finance.py",
                "def _config(account):\n    return account.taxpayer_type_l3 == 'general'\n",
            ),
            (
                "backend/engine_tax_check.py",
                "def check(account):\n    value = getattr(account, 'taxpayer_type_l3', '')\n    return value\n",
            ),
        ],
        [
            (
                "backend/engine_finance.py",
                "def _config(identity):\n    return identity['taxpayer_type_l3'] == 'general'\n",
            ),
            (
                "backend/policy/entity_profile.py",
                "def current(account):\n    return account.taxpayer_type_l3\n",
            ),
            # 血缘声明首参是列引用时同样是声明不是读取（#205；字符串写法见 G-36）
            (
                "backend/engine_finance.py",
                "from lineage import reads\n\nfrom models import TaxpayerTypeHistory\n\n"
                "@reads(TaxpayerTypeHistory.taxpayer_type_l3)\ndef _vat_rate(taxpayer_type):\n"
                "    return taxpayer_type\n",
            ),
        ],
    ),
    "G-28": (
        [
            # 测试体内直调
            ("tests/integration/test_demo.py", "import pytest\n\ndef test_demo(db):\n    if db is None:\n        pytest.skip(\"没有数据\")\n    assert db is not None\n"),
            # 辅助函数内间接调用（cwbb 模板目录的既有写法）
            ("tests/integration/test_demo.py", "import os\nimport pytest\n\ndef _need_template():\n    if not os.path.isdir(\"x\"):\n        pytest.skip(\"缺目录\")\n"),
            # 模块级整段跳过
            ("tests/integration/test_demo.py", "import pytest\n\npytest.skip(\"整模块跳过\", allow_module_level=True)\n"),
            # from pytest import skip 的裸调用
            ("tests/integration/test_demo.py", "from pytest import skip\n\ndef test_demo():\n    skip(\"缺数据\")\n"),
        ],
        [
            # 显式标记是声明，不是运行期跳过。
            ("tests/integration/test_demo.py", "import pytest\n\n@pytest.mark.skip(reason=\"等 #50\")\ndef test_demo():\n    assert 1 + 1 == 2\n"),
            ("tests/integration/test_demo.py", "import os\nimport pytest\n\n@pytest.mark.skipif(not os.path.isdir(\"x\"), reason=\"缺模板目录\")\ndef test_demo():\n    assert 1 + 1 == 2\n"),
        ],
    ),
    "G-29": (
        [
            # 手写价税分离公式（backend）
            ("backend/routers/demo.py", "def split(a, r):\n    return a / (1 + r)\n"),
            # 乘税率后 quantize 无 rounding（HALF_EVEN 漂移，#116 真实 bug 形态）
            ("backend/routers/demo.py", "from utils import Q2\n\ndef tax(x, tax_rate):\n    return (x * tax_rate).quantize(Q2)\n"),
            # 任意乘除结果 quantize 无 rounding 同样拦截（#118：成本/分摊/折旧/报表换算）
            ("backend/cost_engine/demo.py", "from utils import Q2\n\ndef share(total, ratio):\n    return (total * ratio).quantize(Q2)\n"),
            ("backend/services/demo.py", "def unit(value, qty):\n    return (value / qty).quantize(Q2)\n"),
            # 乘常数后 quantize：接收者是 BinOp 的正常命中路径，任何改动后仍必须报红
            ("backend/crud/finance/demo.py", "def f(y, q):\n    return (q * 2).quantize(y)\n"),
            # 前端手写推导公式
            ("frontend/src/utils/demo.js", "export const split = (a, r) => a / (1 + r)\n"),
            ("frontend/src/utils/demo.js", "export const lineTax = (b, taxRate) => b * taxRate\n"),
        ],
        [
            # 消费真相源（backend）
            ("backend/routers/demo.py", "from utils.price import split_amounts\n\ndef split(a, r):\n    return split_amounts(a, r)\n"),
            # 裸名 quantize(...)：_attr_chain 也把它还原成 "quantize"，但接收者是
            # ast.Name（没有 .value）——检测器必须不崩，且不因为还原同名就误报
            # （护栏自身缺陷回归：曾直接 node.func.value 取属性抛 AttributeError）
            ("backend/crud/finance/demo.py", "def f(y, q):\n    return quantize(y)\n"),
            # 接收者是下标/调用结果时同样不在命中范围（不是乘除结果）
            ("backend/crud/finance/demo.py", "from utils import Q2\n\ndef f(y, qs):\n    return qs[0].quantize(Q2)\n"),
            ("backend/crud/finance/demo.py", "from utils import Q2\n\ndef f(y, get_q):\n    return get_q().quantize(Q2)\n"),
            # quantize 显式带 rounding 的乘税率不算口径漂移（仍建议走 tax_from_rate）
            ("backend/routers/demo.py", "from decimal import ROUND_HALF_UP\nfrom utils import Q2\n\ndef tax(x, tax_rate):\n    return (x * tax_rate).quantize(Q2, rounding=ROUND_HALF_UP)\n"),
            # 乘除结果显式 rounding 合规（#118）
            ("backend/cost_engine/demo.py", "from decimal import ROUND_HALF_UP\nfrom utils import Q2\n\ndef share(total, ratio):\n    return (total * ratio).quantize(Q2, rounding=ROUND_HALF_UP)\n"),
            # 结构性明细合计（数量×单价）不是推导公式
            ("frontend/src/utils/demo.js", "export const lineAmount = (row) => row.quantity * row.unit_price\n"),
            # 走推导端点
            ("frontend/src/utils/demo.js", "import { deriveAmounts } from '../api/invoices'\n\nexport async function calc(a, r) {\n  const { data } = await deriveAmounts([{ mode: '价税合计', amount_with_tax: a, tax_rate: r }])\n  return data.results[0]\n}\n"),
        ],
    ),
    "G-35": (
        [
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef balanced(diff):\n    return abs(diff) > Decimal("0.01")\n'),
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef matched(diff):\n    return Decimal("0.02") <= abs(diff)\n'),
        ],
        [
            ("backend/services/demo.py",
             'from utils.price import MONEY_TOLERANCE\n\ndef balanced(diff):\n    return abs(diff) > MONEY_TOLERANCE\n'),
            # quantize 的精度参数不是比较容差
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef cents(value):\n    return value.quantize(Decimal("0.01"))\n'),
            # 非容差值的比较不拦
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef threshold(diff):\n    return abs(diff) > Decimal("0.03")\n'),
        ],
    ),
    "G-36": (
        [
            ("backend/routers/demo.py",
             'def tax(account):\n    return account.taxpayer_type_l3 == "small_scale"\n'),
            ("backend/routers/demo.py",
             'def tax(account):\n    return getattr(account, "taxpayer_type_l3") == "small_scale"\n'),
            ("backend/routers/demo.py",
             'def halved(account):\n    surcharge_halved_l3 = account.taxpayer_type_l3 == "small_scale"\n    return surcharge_halved_l3\n'),
            # 有列引用声明不等于整文件免检：同函数里的业务直读仍报红（#206）
            ("backend/routers/demo.py",
             'from lineage import reads\n\n@reads(Account.taxpayer_type_l3)\ndef tax(account):\n'
             '    return account.taxpayer_type_l3 == "general"\n'),
            # 审查 M7：mcp_server 同为生产码，直读身份定申报期频率必须报红
            ("mcp_server/tools.py",
             'def check(acc, when):\n    return acc.taxpayer_type_l3 == "small_scale"\n'),
        ],
        [
            # 解析器返回的字典键不是直读
            ("backend/routers/demo.py",
             'def identity(db, account, when):\n    return resolve_identity_record(db, account, when)["taxpayer_type_l3"]\n'),
            # 附加税减半读账本配置，不推导
            ("backend/routers/demo.py",
             'def halved(account):\n    return account.surcharge_halved_l3\n'),
            # @reads 声明首参是列引用：属性节点在装饰器首参上，仍是声明不是读取（#205）
            ("backend/routers/demo.py",
             'from lineage import reads\n\nfrom models import Account\n\n@reads(Account.taxpayer_type_l3)\ndef show(account):\n    return account.name\n'),
            # 审查 M7：申报期频率走 policy 唯一映射，不再直读身份
            ("mcp_server/tools.py",
             'from policy.taxpayer_context import vat_declaration_period_of\n\ndef check(acc, when):\n    return vat_declaration_period_of(acc, when)\n'),
            # 展示回显豁免：main.py 端点回显与 prompts 上下文注入不报红
            ("backend/main.py",
             'def confirm(record, account):\n    return {"taxpayer_type": record.taxpayer_type_l3,\n            "account_taxpayer_type": account.taxpayer_type_l3}\n'),
            ("mcp_server/prompts.py",
             'def ctx(account):\n    return {"taxpayer_type": getattr(account, "taxpayer_type_l3", None)}\n'),
        ],
    ),
    "G-37": (
        [
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef surcharge(halved):\n    return Decimal("0.07") * (Decimal("0.5") if halved else Decimal("1"))\n'),
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef edu(rate):\n    return rate * Decimal("0.03")\n'),
        ],
        [
            # 读政策事实
            ("backend/services/demo.py",
             'from policy.surcharge_facts import URBAN_CONSTRUCTION_TAX_RATE_CITY\n\ndef surcharge():\n    return URBAN_CONSTRUCTION_TAX_RATE_CITY.value\n'),
            # quantize 的精度参数不是政策税率
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef cents(value):\n    return value.quantize(Decimal("0.01"))\n'),
            # 全大写命名常量是真相源本体
            ("backend/services/demo.py",
             'from decimal import Decimal\n\nMONEY_TOLERANCE = Decimal("0.01")\n'),
            # 政策阈值不是 0<v<1 的税率/因子
            ("backend/services/demo.py",
             'from decimal import Decimal\n\ndef threshold():\n    return Decimal("300000")\n'),
        ],
    ),
    "G-38A": (
        [
            ("backend/reports/demo.py",
             'def cogs(product):\n    return product.purchase_price_l3\n'),
            ("backend/reports/demo.py",
             'def cogs(product):\n    return getattr(product, "sale_price_l3")\n'),
            ("backend/reports/demo.py",
             'FIELD = "Product.purchase_price_l3"\n'),
            # 旧兼容导出模块不拥有主数据写声明，不继承真实所有者的特许。
            ("backend/commands/product_commands.py",
             'def cogs(product):\n    return product.purchase_price_l3\n'),
        ],
        [
            # 无 L3 后缀的主数据普通字段
            ("backend/reports/demo.py",
             'def name(product):\n    return product.purchase_price\n'),
            # 主数据写侧的实际声明所有者；不是报表成本的计算入口。
            ("backend/commands/product_master_commands.py",
             'def master_default_price(product):\n    return product.purchase_price_l3\n'),
            # 展示层 @reads 声明派生特许（真实模块已补声明）
            ("backend/routers/products.py",
             'def show(product):\n    return product.purchase_price_l3\n'),
        ],
    ),
    "G-38B": (
        [
            ("backend/crud/finance/balance_sheet.py",
             'from sqlalchemy import func\nfrom models import SaleOrder\n\ndef received(db):\n    return db.query(func.sum(SaleOrder.total_price_l1)).scalar()\n'),
            ("backend/reports/demo.py",
             'from models import Expense\n\ndef paid(expenses):\n    return sum([Expense.amount_l1 for e in expenses])\n'),
        ],
        [
            # 库存成本正解：模型不在禁令集
            ("backend/reports/demo.py",
             'from sqlalchemy import func\nfrom models import StockMove\n\ndef stock_value(db):\n    return db.query(func.sum(StockMove.total_cost_l2)).scalar()\n'),
            # 总账 accessor 不是单据合计
            ("backend/reports/demo.py",
             'def receivable(snapshot):\n    return snapshot.bal(ACCOUNTS_RECEIVABLE)\n'),
            # 写侧把明细合计赋给单据 L1 字段，不是报表取数
            ("backend/crud/finance/balance_sheet.py",
             'def recompute(order, lines):\n    order.total_price_l1 = sum(line.amount for line in lines)\n'),
        ],
    ),
    "G-39": (
        [
            ("backend/services/demo.py",
             'def quarter(month):\n    return (month - 1) // 3 + 1\n'),
            ("backend/services/demo.py",
             'def label(year, month):\n    return f"{year}-Q{(month - 1) // 3 + 1}"\n'),
            ("backend/services/demo.py",
             'def quarter_end(period_start):\n    return period_start.month in (3, 6, 9, 12)\n'),
        ],
        [
            # 调用期间的唯一实现
            ("backend/services/demo.py",
             'from utils.period import quarter_of_month\n\ndef quarter(month):\n    return quarter_of_month(month)\n'),
            ("backend/services/demo.py",
             'from utils.period import quarter_bounds\n\ndef bounds(period):\n    return quarter_bounds(period)\n'),
            # 普通乘法不是季度公式
            ("backend/services/demo.py",
             'def total(value):\n    return value * 3 + 1\n'),
        ],
    ),
    "G-40": (
        [
            # 缺行税额时用同一行的另一来源顶替（字典默认值自带替代）
            ("backend/commands/orders/_invoice.py",
             "def build(line_amounts, it):\n    return line_amounts.get('line_tax', it.get('tax_amount'))\n"),
            # 缺行含税额时改用行不含税额（跨金额真相源字段互顶）
            ("backend/commands/orders/_red_cascade.py",
             "def cost(item):\n    return abs(_d(item.amount_with_tax_l1 or item.total_price_l1))\n"),
            # 缺值猜一个硬编码业务值（科目/残值率），业务键集从 models 列名派生
            ("backend/commands/orders/_purchase.py",
             "def build(source):\n    return {'payment_method': source.get('payment_method', 'company')}\n"),
            ("mcp_server/tools.py",
             "def run(arguments):\n    return arguments.get('salvage_rate', 0.05)\n"),
            # 缺库存科目时猜一个科目继续记账（or 科目常量形态）
            ("backend/services/demo.py",
             "def pick(order):\n    return order.inventory_account_code_l3 or INVENTORY_GOODS\n"),
            # 模块限定常量形态同样拦
            ("backend/services/demo.py",
             "import account_codes\n\ndef pick(order):\n"
             "    return order.inventory_account_code_l3 or account_codes.INVENTORY_GOODS\n"),
            # 真相源字段 or 业务词表字面量（#217 扩写；reversal_ops 那处代码位已被
            # #216 消灭，判据此前仍放行这一形状）
            ("backend/services/demo.py",
             'def record(tx):\n    return tx.flow_category_l2 or "operating"\n'),
            # 同一猜测写成关键字实参：`create(..., flow_category="operating")`
            ("backend/commands/finance_commands.py",
             'def make(db, tx):\n    return create_flow(db, flow_category="operating")\n'),
            # 曾误放行的原形在统一键集中必须红：未知 write 的硬编码操作者
            # 不能冒充已经核实的身份；元单位本身不是猜业务值。
            ("backend/services/demo.py",
             "def log_row(db, row):\n    return write(db, operator=\"user\", unit=\"元\")\n"),
            # 同一猜测写成函数默认参数：调用方省略即静默落进猜值
            ("backend/commands/finance_commands.py",
             'def make(db, flow_category: str = "operating"):\n    return flow_category\n'),
            # 同一猜测写成三元：`x if x is not None else "operating"`
            ("backend/services/demo.py",
             'def record(tx):\n    return tx.flow_category_l2 if tx.flow_category_l2 is not None else "operating"\n'),
            # 布尔真相源 .get() 后直接当分支条件：缺键与 False 不可区分（#234 新增1）
            ("backend/services/demo.py",
             'def post(item):\n    if item.get("track_inventory"):\n        return cost_of(item)\n    return Decimal("0")\n'),
            # 同一形状套上 `or False`：BoolOp 里未比较的那一项仍是静默放行（#197 存量烧尽时补）
            ("backend/services/demo.py",
             'def post(item):\n    if item.get("track_inventory") or False:\n        return cost_of(item)\n    return Decimal("0")\n'),
            # 赋值形态（#217 AC1 补的射程）：形状同险，判据此前只看 If/While 条件位，打不中
            ("backend/services/demo.py",
             'def post(item):\n    tracked = item.get("track_inventory") or False\n    return cost_of(item) if tracked else Decimal("0")\n'),
            # return 形态：同一个缺值塌成假值
            ("backend/services/demo.py",
             'def is_tracked(item):\n    return item.get("track_inventory") or False\n'),
            # 属性取法也一样：`obj.<布尔真相源>_lN or False` 与 .get() 同险
            ("backend/services/demo.py",
             'def post(item):\n    tracked = item.track_inventory_l3 or False\n    return tracked\n'),
            # 三元条件位：`True if item.get('x') else False` 与分支条件同一个洞
            ("backend/services/demo.py",
             'def post(item):\n    return True if item.get("track_inventory") else False\n'),
            # 读侧档（#267/#268）：报表金额键缺键折 0——N1 假平衡的原始形状
            ("backend/services/demo.py",
             'def bs_check(bs):\n    return bs.get("total_assets", 0)\n'),
            # 键集档证明：revenue 不是 ORM 列名、也过不了金额词根，只有报表
            # DSL Field.key 登记拦得住；Decimal("0") 同属折 0 形状（#153 豁免不适用金额）
            ("backend/routers/demo.py",
             'def is_caliber(is_data):\n    return is_data.get("revenue", Decimal("0"))\n'),
            # 作用域档证明：routers 装配层同样不享受写路径档的 0 豁免（N2 负费用）
            ("backend/routers/demo.py",
             'def caliber(is_data):\n    return is_data.get("total_operating_expenses", 0.0)\n'),
        ],
        [
            # 缺值直接拒绝，不造替代值
            ("backend/commands/orders/_red_cascade.py",
             'def cost(item):\n    if item.amount_with_tax_l1 is None:\n        raise BusinessError(\n'
             '            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,\n'
             '            data={"field_label": "采购行含税额"})\n    return abs(_d(item.amount_with_tax_l1))\n'),
            # 真·空值默认：保持「没有值」本身，不宣称任何数值
            ("backend/engine_journal.py",
             'def build(source):\n    return source.get("tax_amount", None)\n'),
            ("backend/crud/finance/cash_flow.py",
             'def row(cf_items):\n    return cf_items.get("CF01", "")\n'),
            # 更新沿用：命令未提供则保留原值（PATCH 语义，非兜底）
            ("backend/commands/orders/_invoice.py",
             "def apply(cmd, invoice):\n    return cmd.change_date or invoice.change_date_l1\n"),
            # 业务日期从原单据确定性继承（非金额域，冲红同期规则）
            ("backend/commands/reversal_ops.py",
             "def reverse(date, receipt):\n    return date or receipt.receipt_date_l1\n"),
            # 特许位置：口径11 行税额兜底的唯一实现本体不拦
            ("backend/utils/price.py",
             "def ok(line_amounts, it):\n    return line_amounts.get('line_tax', it.get('tax_amount'))\n"),
            # 显式必填：缺值拒绝而不是猜默认
            ("mcp_server/tools.py",
             "def run(arguments):\n    value = arguments.get('salvage_rate')\n"
             "    if value is None:\n        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={})\n"
             "    return value\n"),
            # 同值自默认：默认值是本函数形参，不是业务猜测
            ("backend/engine_journal.py",
             "def build(source, partner_id):\n    row = {}\n    return row.get('partner_id', partner_id)\n"),
            # or 右侧是形参（调用方给的兜底值），不是硬编码科目猜测
            ("backend/services/demo.py",
             "def pick(code, fallback):\n    return code or fallback\n"),
            # 左侧是函数调用（调用方口径），不在 or 科目判据射程；见 §2.9 未覆盖形态
            ("backend/services/demo.py",
             "def pick(rows):\n    return load_code(rows) or FIXED_ASSETS\n"),
            # 其它模块的同名属性不是 account_codes 科目常量，不能误报
            ("backend/services/demo.py",
             "import settings\n\ndef pick(order):\n"
             "    return order.inventory_account_code_l3 or settings.INVENTORY_GOODS\n"),
            # 入参缺省回退到真相源字段：落向真相源而不是离开它，方向相反属合法（§2.9）
            ("backend/commands/reversal_ops.py",
             'def reverse(date, tx):\n    return date or tx.transaction_date_l1\n'),
            # 错误消息里的展示占位文案：不在封闭业务词表内，不属顶替账面值
            ("backend/commands/orders/_invoice.py",
             'def err(red_invoice):\n    return {"reason": red_invoice.review_reason_l1 or "待人工确认"}\n'),
            # 布尔真相源 `or` 后面落向另一个真相源字段：落点仍是真相源，方向相反属合法
            ("backend/services/demo.py",
             'def post(item, cmd):\n    return item.get("track_inventory") or cmd.track_inventory_l3\n'),
            # 三元写法落向**真·空值**：保持缺值本身，不宣称数值
            ("backend/services/demo.py",
             'def cost(item):\n    shown = item.amount_with_tax_l1 if item.amount_with_tax_l1 is not None else None\n'
             '    return shown\n'),
            # `and` 链里的布尔真相源仍按分支档报，但显式判缺的比较项不报
            ("backend/services/demo.py",
             'def post(item, ok):\n    if ok and item.get("track_inventory") is not None:\n        return cost_of(item)\n    return Decimal("0")\n'),
            # 布尔真相源显式判缺：缺值先抛，再按显式 True/False 分支
            ("backend/services/demo.py",
             'def post(item):\n    if item.get("track_inventory") is None:\n'
             '        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={})\n'
             '    return cost_of(item)\n'),
            # #197 存量烧尽后的实际写法：先落局部值判 None，再按显式真/假分支；
            # 局部变量名上的 `if tracked:` 不是 .get() 静默取值，不在射程
            ("backend/engine_journal.py",
             'def post(item):\n    tracked = item.get("track_inventory")\n    if tracked is None:\n'
             '        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={})\n'
             '    if tracked:\n        return cost_of(item)\n    return Decimal("0")\n'),
            # Explicit actor comes from actual authenticated context, not a guessed
            # ordinary model-column value. Display units remain legal.
            ("backend/services/demo.py",
             "def log_row(db, row, authenticated_actor):\n    return write(db, operator=authenticated_actor, unit=\"元\")\n"),
            # 读侧档正例（#268 要求 5）：真·空值默认照旧放行——None/""/[] 不是金额值
            ("backend/services/demo.py",
             'def note_of(bs):\n    return bs.get("note", "")\n'),
            ("backend/services/demo.py",
             'def rows_of(cf):\n    return cf.get("items", [])\n'),
            ("backend/services/demo.py",
             'def value_of(bs):\n    return bs.get("total_assets", None)\n'),
            # 无默认值的 .get(key)：缺不缺由调用方显式判，不属折 0
            ("backend/services/demo.py",
             "def any_of(data, key):\n    return data.get(key)\n"),
            # 载荷键（非报表 DSL Field.key）的 0 默认不属读侧档——#267 票面「其余
            # 分属别的语义」的档界，误并进键集就会把录入解析判成猜值
            ("backend/services/demo.py",
             'def qty_of(item):\n    return item.get("quantity", 0)\n'),
            # 作用域外（crud 取数层，属另一档定性）同键折 0 不在本档射程——
            # 扩围决定登记 §2.9，先烧尽 #267 存量再谈纳入
            ("backend/crud/finance/demo.py",
             'def filing_of(is_data):\n    return is_data.get("revenue", 0)\n'),
        ],
    ),
    "G-41": (
        [
            # 成功码与校验错误码并列：接口返回 200 还是 422 都算过，真实结果未知
            ("tests/integration/demo.py",
             "def test_report(client):\n    resp = client.get('/api/reports/balance')\n"
             "    assert resp.status_code in (200, 422)\n"),
            # 成功码与 5xx 并列（router 吞异常时尤其危险）
            ("tests/integration/demo.py",
             "def test_cf(client):\n    resp = client.get('/api/reports/cash-flow')\n"
             "    assert resp.status_code in (200, 500)\n"),
            # 成功码与 404 并列（多半是路由写错却常年绿）
            ("tests/integration/demo.py",
             "def test_depr(client):\n    resp = client.get('/api/assets/depreciation')\n"
             "    assert resp.status_code in (200, 404)\n"),
            # 三码混合含成功码 + 非 409 错误码
            ("tests/integration/demo.py",
             "def test_boundary(client):\n    resp = client.post('/api/sales')\n"
             "    assert resp.status_code in (200, 201, 400, 422)\n"),
            # all() 包裹的批量断言同样拦：每个响应仍可能任一成功/失败
            ("tests/integration/demo.py",
             "def test_many(client):\n    resp = [client.get('/api/x')]\n"
             "    assert all(r.status_code in (200, 422) for r in resp)\n"),
        ],
        [
            # 同族 2xx：POST 幂等（新建 201 / 已存在 200）是合法语义
            ("tests/integration/demo.py",
             "def test_create(client):\n    resp = client.post('/api/products')\n"
             "    assert resp.status_code in (200, 201)\n"),
            # 409 豁免：并发/重复提交的正常冲突结果
            ("tests/integration/demo.py",
             "def test_repeat(client):\n    resp = client.post('/api/intakes/1/execute')\n"
             "    assert resp.status_code in (200, 409)\n"),
            # 纯错误码家族：任一校验错误都算「拦截成功」，不含成功码
            ("tests/integration/demo.py",
             "def test_bad_input(client):\n    resp = client.post('/api/sales', json={})\n"
             "    assert resp.status_code in (400, 422)\n"),
            # 直接相等断言，非成员判断
            ("tests/integration/demo.py",
             "def test_ok(client):\n    resp = client.get('/api/health')\n"
             "    assert resp.status_code == 200\n"),
            # 容器是变量，无法判定取值，保守放过
            ("tests/integration/demo.py",
             "ALLOWED = (200, 422)\n\ndef test_dyn(client):\n    resp = client.get('/api/x')\n"
             "    assert resp.status_code in ALLOWED\n"),
        ],
    ),
    "G-42": (
        [
            # 同绑定对象钉定（本规则要抓的核心缺陷）：description/transaction_date_l1/
            # matched_tx_ids 三条列名证据唯一指向 BankStatementLine，amount_l2 不是它的列
            ("backend/demo.py",
             "def load(lines):\n"
             "    for l in lines:\n"
             "        label = l.description\n"
             "        when = l.transaction_date_l1\n"
             "        pairs = l.matched_tx_ids\n"
             "        return l.amount_l2\n"),
            # 同一缺陷形状出现在字典推导式里：for 子句在元素之后，同一推导式内的
            # 访问算同一绑定点
            ("backend/demo.py",
             "def load(lines):\n"
             "    return [{\"id\": l.id, \"date\": l.transaction_date_l1.isoformat(),\n"
             "             \"txs\": l.matched_tx_ids, \"amount\": l.amount_l2} for l in lines]\n"),
            # 模型类名限定：BankStatementLine 没有 amount_l2 列
            ("backend/demo.py", "value = BankStatementLine.amount_l2\n"),
            # 名字存在性：带层级后缀的属性对不进任何映射列
            ("backend/demo.py", "value = obj.not_a_mapped_column_l2\n"),
        ],
        [
            # 同一变量读真实映射列（amount_l1 是 BankStatementLine 的列）
            ("backend/demo.py",
             "def load(lines):\n"
             "    for l in lines:\n"
             "        label = l.description\n"
             "        when = l.transaction_date_l1\n"
             "        pairs = l.matched_tx_ids\n"
             "        return l.amount_l1\n"),
            # 模型类名限定下的真实列
            ("backend/demo.py", "value = BankStatementLine.amount_l1\n"),
            # 测算结果对象字段：名字不是列，但登记在 _G42_RESULT_OBJECT_FIELDS 放行
            # （样例只取仍登记且宿主仍读取的字段——登记条目随宿主读取消失即作废）
            ("backend/engine_tax.py",
             "def show(results):\n"
             "    for r in results:\n"
             "        if r.delta_l2:\n"
             "            return r.tax_payable_l2\n"),
            # getattr 字符串形态不在射程（边界）
            ("backend/demo.py", "value = getattr(obj, \"amount_l2\")\n"),
            # 跨关系链不在射程：quantity_l4 是 Inventory 的列，p.inventory 是关系（边界）
            ("backend/demo.py", "qty = p.inventory.quantity_l4\n"),
        ],
    ),
    "G-43": (
        [
            # 前端另写一份「来源类型 → 中文标签」映射（本判据的主形态）
            ("frontend/src/utils/demo.js",
             "const labels = {\n  account_move: '凭证', report_version: '报表版本',\n}\n"),
            # 「旧别名 → 新取值」改名表同样抄本：界面按它发出的取值后端不认，直接 422
            ("frontend/src/utils/demo.js",
             "const map = {\n  account_move: 'account_move', rule: 'rule',\n}\n"),
            # vue 单文件组件里的一个配对也算抄本（枚举加一种，这里不会跟着长）
            ("frontend/src/views/Demo.vue",
             "const sourceLabels = { intake_fact: '资料事实' }\n"),
            # B 删掉的真实形态：报表族与单据族词混在一张标签表里（reportFill.js:248-252）。
            # 收窄后仍要抓得住——判据认报表族那一段，不因为掺了单据族词就放过
            ("frontend/src/utils/reportFill.js",
             "const TRACE_SOURCE_TYPE_LABELS = {\n"
             "  account_move: '凭证', business_fact: '业务事实', bank_transaction: '银行流水',\n"
             "  report_version: '报表版本', intake_fact: '资料事实', personal_advance: '个人垫付',\n"
             "  rule: '规则',\n}\n"),
            # 真实改名表形态（reportFill.js:241-245）：报表族键配另一个来源类型取值
            ("frontend/src/utils/reportFill.js",
             "const TRACE_SOURCE_TYPE_MAP = {\n"
             "  account_move: 'account_move', report_version: 'report_version',\n"
             "  bank_txn: 'bank_transaction', intake_fact: 'intake_fact',\n}\n"),
        ],
        [
            # 接 /api/enums 下发的标签：正常用法
            ("frontend/src/utils/demo.js",
             "export function sourceRefLabel(sourceType, enums) {\n"
             "  return enums?.labels?.source_ref_types?.[sourceType] || '来源'\n}\n"),
            # 单值出现不判：分支判断用的是取值本身，不是抄清单
            ("frontend/src/views/Demo.vue",
             "if (trace.source_type === 'account_move') {\n  return showJournal(trace)\n}\n"),
            # 构造一条来源引用：键是字段名 source_type，值只是一个取值
            ("frontend/src/utils/demo.js",
             "const link = { source_type: 'report_version', source_id: String(trace.version_id) }\n"),
            # 真实误拦形状之一：知识规则的「交易场景」词表，personal_advance 只是与
            # 单据族同名的场景码，不是来源类型（#203/#211 两族不并表）。收窄后必须不报
            ("frontend/src/views/KnowledgeRules.vue",
             "const TRANSACTION_SCENE_LABELS = {\n"
             "  sales: '销售', wage: '工资', fixed_asset: '固定资产',\n"
             "  expense: '费用', personal_advance: '个人垫付', non_operating: '营业外',\n}\n"),
            # 真实误拦形状之二：操作日志的「业务对象类型」列，product/invoice 在这里
            # 是日志对象不是来源。收窄后必须不报
            ("frontend/src/views/Logs.vue",
             "const entityLabel = (type) => ({ product: '商品', supplier: '供应商',\n"
             "  purchase_order: '采购单', sale_order: '销售单', expense: '费用',\n"
             "  invoice: '发票', personal: '个人流水' }[type] || type)\n"),
        ],
    ),
    "G-49": (
        [
            # 调用点自己算借-贷：本判据的主形态（改造前 case_judgement/
            # reports/inventory/routers/projects 就是这个形状）
            ("backend/routers/demo.py",
             "def total(rows):\n    return sum((debit - credit for debit, credit in rows), D0)\n"),
            ("backend/knowledge/demo.py", "def expense_net(debit, credit):\n    return (debit - credit).quantize(Q2)\n"),
            # 属性形态：line.debit / AccountMoveLine.debit_l2 同样是分录行借贷字段
            ("backend/reports/demo.py", "def line_amount(line):\n    return line.debit - line.credit\n"),
            ("backend/services/demo.py",
             "def signed(row):\n    return AccountMoveLine.debit_l2 - AccountMoveLine.credit_l2\n"),
            # 金额转换 helper 包裹的借贷字段相减：helper 只做类型转换，定号语义没变，
            # 但短名读数让词根与层级后缀都看不见——G-49 与 G-50 两面都漏的正是这个形状
            ("backend/crud/finance/demo.py",
             "def amount(row):\n    return _d(row.debit_l2) - _d(row.credit_l2)\n"),
            ("backend/crud/finance/demo.py",
             "def net(debit, credit):\n    return to_decimal(debit) - to_decimal(credit)\n"),
            # SQL 字符串里手写减法（legacy 直查与迁移体检的形状）
            ("backend/crud/demo.py",
             'SQL = "SELECT SUM(debit_l2 - credit_l2) FROM account_move_lines"\n'),
            # 视图之外再抄一份按科目类型定号的 CASE（列换了别名，减号形状看不见）
            ("backend/migrations/demo.py",
             'SQL = ("CASE WHEN la.account_type LIKE \'asset%\' " '
             '"THEN ml.d - ml.c ELSE ml.c - ml.d END")\n'),
        ],
        [
            # 调符号池：定号算法不落在调用点
            ("backend/routers/demo.py",
             "from domain.ledger_sign import signed_by_side\n\n"
             "def amount(debit, credit):\n    return signed_by_side(debit, credit, 'debit')\n"),
            # 读视图的带号列
            ("backend/migrations/demo.py",
             'SQL = ("SELECT COALESCE(SUM(signed_amount), 0) FROM v_account_move_lines_signed"\n'
             '       " WHERE ledger_account_id = :ledger_account_id")\n'),
            # 校验式不判：abs(借-贷) 与容差比较是借贷平衡校验，留在读侧（§8.1 硬约束 6）
            ("backend/rules/runtime_checks.py",
             "def check(debit, credit):\n    return abs(debit - credit) > TOLERANCE\n"),
            # 消息串里的减号只是展示，不产出带号金额
            ("backend/rules/demo.py",
             'def msg(debit, credit):\n    return f"借贷不平，差 {debit - credit}"\n'),
            # 校验式调符号池（批准形状）：abs 里套 signed_by_side，不产出带号金额
            ("backend/rules/runtime_checks.py",
             "from domain.ledger_sign import signed_by_side\n\n"
             "def check(debit, credit):\n"
             '    return abs(signed_by_side(debit, credit, "net")) > TOLERANCE\n'),
            # 短名变量减法不在本判据射程（展示层跨字段减法，公式池逐条定性的范围）
            ("backend/crud/demo.py", "def net(d, c):\n    return d - c\n"),
            # helper 包裹的**非**借贷字段不属定号：只认实参就是借贷字段这一种形态
            ("backend/crud/finance/demo.py",
             "def total(a, b):\n    return _d(a) - _d(b)\n"),
            # abs(...) 借贷平衡校验不判：校验式留在读侧（§8.1 硬约束 6）
            ("backend/crud/finance/demo.py",
             "def balanced(debit, credit):\n    return abs(_d(debit) - _d(credit)) > TOLERANCE\n"),
            # CASE 按科目类型分标签，不涉定号：没有减号就不算重算方向
            ("backend/routers/demo.py",
             'SQL = ("SELECT CASE WHEN la.account_type = \'asset\' THEN \'资产\' ELSE \'负债\' END"\n'
             '       " FROM ledger_accounts la")\n'),
            # 符号池本体：唯一实现的定义处
            ("backend/domain/ledger_sign.py",
             "def signed(debit, credit, account_type):\n    return debit - credit\n"),
        ],
    ),
    "G-50": (
        [
            # 主形态：路由装配层手写跨字段金额减法（验收注入同款）
            ("backend/routers/demo.py",
             "def row_value(item):\n    x = (item.amount_l1 - item.tax_amount_l1) * 2\n    return x\n"),
            # helper 包裹的短名读数同样是金额身份：/balance-sheet 的 balanced 校验
            # 就是这个形状，摘掉 `# @verifies:` 必须回到红（形状对照测试另钉）
            ("backend/routers/demo.py",
             "def balance(ta, tle):\n    return abs(to_decimal(ta) - to_decimal(tle)) < MONEY_TOLERANCE\n"),
            # 跨字段乘法：余额×费率这类派生在装配层重写即漂移
            ("backend/routers/demo.py",
             "def scaled(row):\n    return row.balance_l3 * row.rate_l3\n"),
            # 跨字段除法：均价派生（G-29 管公式形状，本判据管金额身份）
            ("backend/routers/demo.py",
             "def unit_price(row):\n    return row.total_price_l1 / row.quantity_l1\n"),
            # @verifies 只豁免减法：同函数里出现乘法必须仍红
            ("backend/routers/demo.py",
             "def check(amount_l1, tax_amount_l1):\n    # @verifies: 校验差值读数，不派生新金额。\n"
             "    return amount_l1 * tax_amount_l1\n"),
            # 单侧 + 标量档：一个金额操作数乘除数字字面量/普通标量就派生新金额
            ("backend/routers/demo.py", "def half(item):\n    return item.amount_l1 / 2\n"),
            ("backend/routers/demo.py", "def twice(o):\n    return o.total_price_l1 * 12\n"),
            ("backend/routers/demo.py",
             "def scaled(amount, factor):\n    return amount * factor\n"),
            # 豁免不对文件失明：同文件里未标注的减法照判
            ("backend/routers/demo.py",
             "def verify(a_l1, b_l1):\n    # @verifies: 校验。\n    return a_l1 - b_l1\n\n\n"
             "def derive(a_l1, b_l1):\n    return a_l1 - b_l1\n"),
        ],
        [
            # 调符号池取带号数：装配层只搬运
            ("backend/routers/demo.py",
             "from domain.ledger_sign import signed_by_side\n\n\n"
             "def net(row):\n    return signed_by_side(row.debit_l2, row.credit_l2, 'net')\n"),
            # 校验式调符号池：abs(signed...) 与两个池读数的差值读数都不产出新金额
            ("backend/routers/demo.py",
             "from domain.ledger_sign import signed_aml_amount\n\n\n"
             "def gap(a, b):\n    return signed_aml_amount(a.debit_l2, a.credit_l2, a.account_type) "
             "- signed_aml_amount(b.debit_l2, b.credit_l2, b.account_type)\n"),
            # @verifies 标注的减法：平衡校验留在读侧
            ("backend/routers/demo.py",
             "def check(amount_l1, tax_amount_l1):\n    # @verifies: 含税 对 不含税+税额，差值只判平衡。\n"
             "    return amount_l1 - tax_amount_l1\n"),
            # 借贷字段成对相减属 G-49 符号池射程，G-50 不重复判
            ("backend/routers/demo.py", "def net(line):\n    return line.debit - line.credit\n"),
            ("backend/routers/demo.py", "def net2(debit, credit):\n    return _d(debit) - _d(credit)\n"),
            # 日期运算：两个层级后缀日期列相减不是金额减法
            ("backend/routers/demo.py", "def span(s, e):\n    return e.end_date_l2 - s.start_date_l1\n"),
            # timedelta 运算同理
            ("backend/routers/demo.py",
             "from datetime import timedelta\n\n\n"
             "def due(t, n):\n    return t + timedelta(days=n.days_l1)\n"),
            # 纯字面量算术：无标识符，跨不了字段
            ("backend/routers/demo.py", "CHUNK_BYTES = 5 * 1024 * 1024\n"),
            # 分页算式：page/page_size 不顶金额身份
            ("backend/routers/demo.py", "def offset_of(page, page_size):\n    return (page - 1) * page_size\n"),
            # 百分比读数换算：乘字面量 100 用于显示
            ("backend/routers/demo.py", "def pct(row):\n    return row.tax_rate_l2 * 100\n"),
            # 赋值目标名为 diff 的零散减法
            ("backend/routers/demo.py",
             "def note(bal):\n    diff = bal.balance_l3 - bal.used_l3\n    return diff\n"),
            # 加减一个标量不是派生新金额（同一金额的平移），不属本判据
            ("backend/routers/demo.py", "def bump(item):\n    return item.amount_l1 + 5\n"),
        ],
    ),
    "G-31": (
        [
            # 业务代码散写科目字面量（字典值/字符串前缀判断/常量赋值都是账套编码）
            ("backend/engine_journal.py", "def lines():\n    return [{\"account_code\": \"2202\", \"credit\": 1}]\n"),
            ("backend/services/demo.py", "def check(code):\n    return code.startswith(\"2241\")\n"),
            ("backend/crud/demo.py", "PAYABLE = \"2202\"\n"),
            # 校验正则抄写科目候选集（含真相源派生 pattern 的标准 (?:...) 形态）
            ("backend/schemas/demo.py",
             "from pydantic import Field\n\nGAIN = Field(default=None, pattern=r\"^(6601|6301)$\")\n"),
            ("backend/schemas/demo.py",
             "from pydantic import Field\n\nGAIN = Field(default=None, pattern=r\"^(?:6601|6301)$\")\n"),
            # 未建账的附录科目（1411 周转材料）此前结构性看不见：它故意不进
            # CHART_OF_ACCOUNTS，判据只从账套清单派生期望集就永远抓不到它散写（#230）
            ("backend/reports/definitions/balance_sheet.py",
             'def lines():\n    return [Field("turnover_materials", "周转材料", source=LEDGER_BALANCE(["1411"]))]\n'),
            # 历史口径编号（1402 旧账套在产品）同样按登记表派生，散写即红
            ("backend/knowledge/case_judgement.py",
             "def codes():\n    return ('1402', '1403')\n"),
            # 退役编号散写同样拦不住过；去处是登记表而不是命名常量（账套里没有这个号）
            ("backend/services/demo.py",
             'def retired():\n    return ["4101"]\n'),
        ],
        [
            # 消费真相源命名常量
            ("backend/engine_journal.py", "from account_codes import ACCOUNTS_PAYABLE\n\ndef lines():\n    return [{\"account_code\": ACCOUNTS_PAYABLE, \"credit\": 1}]\n"),
            # 文档字符串提及编码不是散写
            ("backend/services/demo.py", "def doc():\n    \"\"\"2202 是应付账款，见 account_codes。\"\"\"\n    return None\n"),
            # 科目家族前缀（如 "222" 匹配 2221xx）不是账套编码，不拦
            ("backend/rules/journal_rules.py", "def rules():\n    return {\"must_have_debit\": [\"222\"]}\n"),
            # 完整编码不在账套清单（如父科目下未开子科目的其他段位）不拦
            ("backend/engine_journal.py", "def label():\n    return \"2229\"\n"),
            # pattern 由真相源派生常量传入，不手写候选集
            ("backend/schemas/demo.py",
             "from pydantic import Field\nfrom account_codes import GAIN_ACCOUNT_PATTERN\n\n"
             "GAIN = Field(default=None, pattern=GAIN_ACCOUNT_PATTERN)\n"),
            # 未建账附录科目按登记表取值：真散写红的同一形状换成登记入口就该绿
            ("backend/reports/definitions/balance_sheet.py",
             'from account_codes import APPENDIX_UNSEEDED_CODES\n\n'
             'def lines():\n    return [Field("turnover_materials", "周转材料",'
             ' source=LEDGER_BALANCE([APPENDIX_UNSEEDED_CODES["周转材料"]]))]\n'),
            # 历史口径编号同理
            ("backend/knowledge/case_judgement.py",
             'from account_codes import LEGACY_ACCOUNT_CODES\n\n'
             'def codes():\n    return (LEGACY_ACCOUNT_CODES["在产品"], RAW_MATERIALS)\n'),
            # 唯一入口特许位仍绿：编号就写在 account_codes.py 本体里
            ("backend/account_codes.py",
             'APPENDIX_UNSEEDED_ACCOUNTS = (\n    ("1411", "周转材料"),\n)\n'),
        ],
    ),
    "G-32": (
        [
            # 业务代码散写实体类型字符串（比较/赋值都是结算与核销消费的业务键）
            ("backend/services/demo.py", "def check(payment):\n    return payment.related_entity_type == \"fixed_asset\"\n"),
            ("backend/crud/demo.py", "def rows(items):\n    return [i for i in items if i.source_model == \"purchase_order\"]\n"),
            ("backend/commands/demo.py", "entry.source_type = \"personal_advance\"\n"),
            # #148 漏烧根因：period_close 已在 EntityType，但未纳入旧业务键子集
            ("backend/crud/demo.py", "def closed(move):\n    return move.source_model == \"period_close\"\n"),
            # 校验正则抄写实体候选集（含真相源派生 pattern 的标准 (?:...) 形态）
            ("backend/schemas/demo.py",
             "from pydantic import Field\n\nORDER = Field(default=None, pattern=r\"^(sale_order|purchase_order)$\")\n"),
            ("backend/schemas/demo.py",
             "from pydantic import Field\n\nORDER = Field(default=None, pattern=r\"^(?:sale_order|purchase_order)$\")\n"),
            # 归集台账引用键同样受拦（#164）
            ("backend/services/demo.py", "def rows(entries):\n    return [e for e in entries if e.source_type == \"project_cost_entry\"]\n"),
            # related_entity_type 是 EntityType 的消费字段，关键字参数形态必须拦
            # （OCR 审查 M2：漏登记时该形态零命中，backend 的 bank/冲红/归集调用点失防）
            ("backend/commands/demo.py", "def bank(engine):\n    return engine.record_transaction(related_entity_type=\"invoice\")\n"),
            # 字典里实体字段的**值**是散写；键（API/存储表面）才是豁免对象
            # （OCR 审查 M3：整条 Dict 一刀切豁免，最自然的散写形态整类逃逸）
            ("backend/commands/demo.py", "def voucher():\n    return {\"source_model\": \"year_close\", \"source_id\": 1}\n"),
            # business_source 的 'model' 键按约定承载来源实体
            ("backend/commands/demo.py", "def log():\n    return {\"model\": \"inventory_adjustment\", \"status\": \"posted\"}\n"),
            # move_type（凭证类型）与 subject_type（业务事实挂载对象）同属消费字段
            ("backend/commands/demo.py", "def approval():\n    move_type = \"inventory_loss_approved\"\n    return move_type\n"),
            ("backend/services/demo.py", "def subject(subject_type):\n    return subject_type == \"product\"\n"),
            # #210 形状判据：来源引用载荷的类型/标识成对、标识非空、类型不写字面量
            ("backend/services/demo.py",
             "from operation_result import EntityType\n\ndef src(i):\n"
             "    return {\"source_type\": EntityType.INVOICE.value, \"source_id\": \"\", \"role\": \"evidence\"}\n"),
            ("backend/services/demo.py",
             "from operation_result import EntityType\n\ndef src(i):\n"
             "    return {\"source_type\": EntityType.INVOICE.value, \"verification\": \"system_query\"}\n"),
            # 第三种写法（不在两族词汇表里）只有形状判据抓得到：管值判据看不见 bank_txn
            ("backend/services/demo.py",
             "def src(i):\n    return {\"source_type\": \"bank_txn\", \"source_id\": i, \"note\": \"流水\"}\n"),
            # #210 收紧豁免：实体/来源字段的 Literal 标注是抄一份实体取值，不再豁免
            ("backend/schemas/demo.py",
             "from typing import Literal\n\ndef record():\n"
             "    subject_type: Literal[\"product\", \"personal_advance\"] = \"\"\n    return subject_type\n"),
        ],
        [
            # 消费真相源枚举成员
            ("backend/services/demo.py", "from operation_result import EntityType\n\ndef check(payment):\n    return payment.related_entity_type == EntityType.FIXED_ASSET.value\n"),
            # 归集台账引用走枚举成员（#164）
            ("backend/services/demo.py", "from operation_result import EntityType\n\ndef rows(entries):\n    return [e for e in entries if e.source_type == EntityType.PROJECT_COST_ENTRY.value]\n"),
            # 关键字参数形态同样消费枚举成员，不拦
            ("backend/commands/demo.py",
             "from operation_result import EntityType\n\n"
             "def bank(engine):\n    return engine.record_transaction(related_entity_type=EntityType.INVOICE.value)\n"),
            # 文档字符串提及实体名不是散写
            ("backend/crud/demo.py", "def doc():\n    \"\"\"purchase_order 的付款状态由付款记录与垫付明细决定。\"\"\"\n    return None\n"),
            # Literal[...] 类型标注元素是类型系统表面，豁免
            ("backend/schemas/demo.py", "from typing import Literal\n\nSETTLED = Literal[\"personal_advance\", \"payment\"]\n"),
            # 枚举值存在但比较对象不是实体字段（普通业务类型）不拦
            ("backend/commands/demo.py", "def kind(row):\n    return row.kind == \"sale_return\"\n"),
            # 命令返回字典的键是 API 表面，不是实体类型散写（posted["invoice"]）
            ("backend/commands/demo.py", "def get(posted):\n    return posted[\"invoice\"]\n"),
            # 字典的键是 API/存储表面，豁免；只有值受判
            ("backend/commands/demo.py", "def keys():\n    return {\"invoice\": 1, \"payment\": 2}\n"),
            # 非实体字段的字典值不拦（partner_type 是合作伙伴命名空间）
            ("backend/commands/demo.py", "def row():\n    return {\"partner_type\": \"customer\", \"amount\": 1}\n"),
            # 账户类型分类（asset/expense/income）与实体键在 "expense" 上同名，属另一命名空间
            ("backend/engine_ledger.py", "def check(account):\n    return account.account_type.startswith(\"expense\")\n"),
            # pattern 由真相源派生常量传入，不手写候选集
            ("backend/schemas/demo.py",
             "from pydantic import Field\nfrom enums import INVOICE_LINK_ORDER_TYPE_PATTERN\n\n"
             "ORDER = Field(default=None, pattern=INVOICE_LINK_ORDER_TYPE_PATTERN)\n"),
            # #210：来源引用走值对象，形状判据不再命中
            ("backend/services/demo.py",
             "from operation_result import EntityType\nfrom source_ref import SourceRef\n\n"
             "def src(i):\n    return SourceRef.document(EntityType.INVOICE, i).to_dict(role=\"evidence\")\n"),
            # #203 第 12 条边界：证据的 source_type（录入方式/官方文件出处）不带链接载荷键，
            # 不是来源引用，形状判据不碰
            ("backend/services/business_facts.py",
             "def detail(record):\n    return {\"source_type\": record.source_type, \"source_detail\": record.source_detail}\n"),
            # 模型列的关键字写入属列形状（票 #211），本判据只看字典载荷
            ("backend/commands/demo.py",
             "from operation_result import EntityType\n\n"
             "def entry(models):\n    return models.ProjectCostEntry(source_type=EntityType.PROJECT_ISSUE.value)\n"),
            # 与实体字段无关的 Literal 标注继续豁免（报表类型、单位等命名空间）
            ("backend/schemas/demo.py",
             "from typing import Literal\n\nSTATEMENT = Literal[\"balance_sheet\", \"income_statement\"]\n"),
            # #210 收紧后的正确写法：实体字段的接口取值引用 enums 派生 pattern
            # （打包目标 Python 3.10+，不用 3.11 才合法的 `Literal[*元组]`）
            ("backend/schemas/demo.py",
             "from pydantic import Field\nfrom enums import BUSINESS_FACT_SUBJECT_PATTERN\n\n"
             "class Record:\n    subject_type: str = Field(..., pattern=BUSINESS_FACT_SUBJECT_PATTERN)\n"),
        ],
    ),
    "G-33": (
        [
            # 抄写枚举集合：≥2 项全部来自同一真相源集合（子集同样算抄本）
            ("backend/services/demo.py", "def allowed():\n    return [\"在用\", \"停用\"]\n"),
            ("backend/commands/demo.py", "LOCKED = (\"paid\", \"partial\")\n"),
            # 真相源集合用外部枚举成员引用拼出（["income", EntityType.EXPENSE.value]）时，
            # 抄本同样要命中（#144 补的解析口）
            ("backend/services/demo.py", "TYPES = [\"income\", \"expense\"]\n"),
            # 校验正则抄写候选集（含真相源派生 pattern 的标准 (?:...) 形态）
            ("backend/schemas/demo.py", "DIRECTION = Field(..., pattern=\"^(in|out)$\")\n"),
            ("backend/schemas/demo.py", "DIRECTION = Field(..., pattern=\"^(?:in|out)$\")\n"),
            # 前端下拉选项数组与 el-option 字面量组
            ("frontend/src/views/demo.vue", "<script setup>\nconst options = [\"在用\", \"停用\", \"报废\", \"已冲红\"]\n</script>\n"),
            ("frontend/src/views/demo.vue", "<template>\n  <el-option label=\"在用\" value=\"在用\" />\n  <el-option label=\"停用\" value=\"停用\" />\n</template>\n"),
            # #331：schema Literal 把值集抄进类型标注（真值集子集同样命中）
            ("backend/schemas/demo.py", "from typing import Literal\n\nKIND = Literal['materials', 'resale']\n"),
            # #331：对象字面量键位枚举枚举值（键集 = 值集的键位投影）
            ("frontend/src/views/demo.vue", "<script setup>\nconst labels = { resale: '销售商品', service: '维修等服务' }\n</script>\n"),
        ],
        [
            # 引用真相源常量
            ("backend/services/demo.py", "from enums import ASSET_STATUS\n\n\ndef allowed():\n    return list(ASSET_STATUS)\n"),
            # 散值不判：单个枚举值在 in/out、pending 这类跨命名空间同名词上必然误报
            ("backend/services/demo.py", "def status():\n    return \"在用\"\n"),
            # 候选值不属于同一集合（跨命名空间）不判
            ("backend/services/demo.py", "def mixed():\n    return [\"在用\", \"income\"]\n"),
            # 正则候选不是枚举值
            ("backend/schemas/demo.py", "CODE = Field(..., pattern=\"^(A1|B2)$\")\n"),
            # 文档字符串里的枚举名提及
            ("backend/services/demo.py", "def doc():\n    \"\"\"在用与停用资产都参与折旧，报废不参与。\"\"\"\n    return None\n"),
            # 前端由真相源渲染下拉，不写死选项
            ("frontend/src/views/demo.vue", "<template>\n  <el-option v-for=\"opt in store.assetStatusOptions\" :key=\"opt.value\" :label=\"opt.label\" :value=\"opt.value\" />\n</template>\n"),
            # Literal 值不在同一真相源集合（另一命名空间）不判
            ("backend/schemas/demo.py", "from typing import Literal\n\nUNIT = Literal['元', '万元']\n"),
            # 对象键位不属枚举值（布局尺寸这类自家词表）不判；键位由真相源派生的映射不判
            ("frontend/src/views/demo.vue", "<script setup>\nconst size = { width: 100, height: 200 }\nconst labels = enumsStore.purposeLabels\n</script>\n"),
            # 对象键位后接冒号以外的形态（三元、方法名）不算键，不判
            ("frontend/src/views/demo.vue", "<script setup>\nconst opt = ok ? 'resale' : 'service'\nfunction resale() {}\n</script>\n"),
        ],
    ),
    "G-34": (
        [
            # details 里拼集合字面量：用户看到的是 ['房租', ...] 而不是顿号清单
            ("backend/routers/demo.py",
             'raise BusinessError(data={"details": f"费用类别 \'{c}\' 不合法，合法值: {EXPENSE_CATEGORIES}"})\n'),
            # details 拼局部变量同样拦：判据在「details 里出现合法值」，不看变量名大小写
            ("backend/routers/demo.py",
             'raise BusinessError(data={"details": f"category \'{c}\' 不合法，\'{t}\' 的合法值: {allowed}"})\n'),
            # details 写死清单
            ("backend/services/demo.py",
             'raise BusinessError(data={"details": "合法值：在用、停用、报废"})\n'),
            # 句子内抄本：不在 details 里也拦（G-33 只看集合字面量，够不到这里）
            ("backend/routers/demo.py",
             'return {"violations": [f"不支持的折旧方法: {m}，合法值：直线法、双倍余额递减法、年数总和法"]}\n'),
            # mcp_server 的助手侧消息同口径
            ("mcp_server/demo.py",
             'raise BusinessError(data={"details": f"类型不合法，合法值: {VALID_ORDER_TYPES}"})\n'),
            # pydantic 校验器的 ValueError 会被包进 422 消息，同样是用户可见文本
            ("backend/schemas/demo.py",
             'def check(cls, value):\n    raise ValueError(f"functional_category 必须是 {EXPENSE_FUNCTIONAL_CATEGORIES} 之一")\n'),
            # list(...) 包装也算内插集合
            ("backend/schemas/demo.py",
             'def check(cls, value):\n    raise ValueError(f"方向必须是 {list(INVOICE_DIRECTION_VALUES)} 之一")\n'),
        ],
        [
            # 注册模板 + 真相源派生文本：唯一正确写法
            ("backend/routers/demo.py",
             'from errors import legal_values_text\n\n'
             'raise BusinessError(code=ErrorCode.EXPENSE_CATEGORY_INVALID,\n'
             '    data={"category": c, "valid_values_text": legal_values_text(EXPENSE_CATEGORIES)})\n'),
            # 422 处理器：合法值来自运行时 join，字面文本里不写清单
            ("backend/main.py",
             'return f"字段“{label}”的值“{value}”不合法，合法值：{\'、\'.join(allowed)}"\n'),
            # 折旧方法提示由真相源派生的常量拼入
            ("backend/routers/demo.py",
             'return {"violations": [f"不支持的折旧方法：{m}，合法值：{_DEPRECIATION_METHOD_TEXT}"]}\n'),
            # 校验器里也用 legal_values_text 渲染，并给中文标签而不是英文字段名
            ("backend/schemas/demo.py",
             'def check(cls, value):\n    raise ValueError(\n'
             '        f"费用功能分类“{value}”不合法，合法值：{legal_values_text(EXPENSE_FUNCTIONAL_CATEGORIES)}")\n'),
            # 一条错误码服务多种校验时，details 里也允许合法值，但必须走 sanctioned 渲染器
            ("backend/services/demo.py",
             "raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,\n"
             "    data={'details': f'规则领域“{domain}”不合法，合法值：{legal_values_text(DOMAINS)}'})\n"),
            # details 里没有合法值：普通中文业务提示不受约束
            ("backend/commands/demo.py",
             'raise BusinessError(data={"details": "费用日期与垫付日期不同，请先登记公司应付费用"})\n'),
            # 注册模板用占位符，不算抄本
            ("backend/errors.py",
             'ERROR_REGISTRY = {\n    ErrorCode.X: (422, ActionType.USER_SELECT,\n'
             '        "费用类别“{category}”不合法，合法值：{valid_values_text}",\n'
             '        "STOP_RETRYING."),\n}\n'),
            # 文档字符串里的口径说明不算抄本
            ("backend/services/demo.py",
             'def doc():\n    """合法值：在用、停用、报废，三者参与折旧口径不同。"""\n    return None\n'),
        ],
    ),
    "G-51": (
        [
            # 只摘不装：同进程后续用例在没有防线的库上跑（#256 的缺陷形状）
            ("tests/invariants/demo.py",
             'def test_guard(db):\n'
             '    db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_account_move_lines"))\n'
             '    assert db.query(Model).count() == 0\n'),
            # 函数开头装过一次不算恢复：摘在前、装必须在后
            ("tests/invariants/demo.py",
             'def test_drop_one(db):\n'
             '    run_immutable_triggers(db.bind)\n'
             '    db.execute(text("DROP TRIGGER IF EXISTS trg_check_stock_moves_insert"))\n'
             '    assert "trg_check_stock_moves_insert" not in installed(db)\n'),
            # 行级约束触发器同族，仓内脚本也是射程
            ("scripts/migrate_demo.py",
             'def wipe(engine):\n'
             '    engine.execute(text("DROP TRIGGER IF EXISTS trg_check_account_move_lines_update"))\n'
             '    engine.commit()\n'),
        ],
        [
            # 摘完在收尾装回（顺序正确）
            ("tests/invariants/demo.py",
             'def test_guard(db):\n'
             '    db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_account_move_lines"))\n'
             '    assert db.query(Model).count() == 0\n'
             '    run_immutable_triggers(db.bind)\n'),
            # try/finally 恢复（造脏数据的标准形状）
            ("tests/integration/demo.py",
             'def test_return(db):\n    try:\n'
             '        db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_stock_moves"))\n'
             '        db.execute(text("UPDATE stock_moves SET total_cost_l2 = NULL"))\n'
             '    finally:\n        immutable_triggers.run(database._engine)\n'),
            # 属性写法也算恢复
            ("tests/integration/demo.py",
             'def test_reinstall(db):\n'
             '    db.execute(text("DROP TRIGGER IF EXISTS trg_check_bank_transactions_insert"))\n'
             '    immutable_triggers.run(db.bind)\n'),
            # 摘的不是账本防线（别的触发器不属本判据）
            ("tests/integration/demo.py",
             'def test_other(db):\n'
             '    db.execute(text("DROP TRIGGER IF EXISTS trg_audit_row_stamp"))\n'),
            # 模块级常量里的 SQL 不判：没有函数作用域可配对，交给评审
            ("scripts/migrate_demo.py",
             'DISARM_SQL = "DROP TRIGGER IF EXISTS trg_immutable_account_moves"\n'),
        ],
    ),
    "G-53": (
        [
            # 展示层直调过账原语（#271 的缺陷形状）
            ("backend/routers/probe_write.py",
             'from finance_integration import post_journal\n\n'
             'def create(db, account_id):\n'
             '    post_journal(db, account_id, "fixed_asset_purchase", {})\n'),
            # 只 import 不调用也算：拿到写原语的引用就绕开了命令层
            ("backend/routers/probe_import.py",
             'from finance_integration import reverse_journal\n'),
            # 函数内 import + 调用（tax_declaration 的 force 分支形状）
            ("backend/routers/probe_inline.py",
             'def drop(db, account_id):\n'
             '    from finance_integration import reverse_journal\n'
             '    reverse_journal(db, account_id, "vat_transfer_out", 1, force=True)\n'),
        ],
        [
            # 读侧符号不误伤：bootstrap 的建账入口
            ("backend/routers/probe_bootstrap.py",
             'from services.finance_reads import ensure_ledger_id as get_or_create_ledger_id\n\n'
             'def init(db, account_id):\n'
             '    get_or_create_ledger_id(db, account_id)\n'),
            # 读侧符号不误伤：只读取 ledger_id
            ("backend/routers/probe_read.py",
             'from services.finance_reads import existing_ledger_id\n\n'
             'def plan(db, account_id):\n'
             '    return existing_ledger_id(db, account_id)\n'),
            # 经命令层 dispatch 是正确写法
            ("backend/routers/probe_dispatch.py",
             'from commands.finance_commands import ReverseCashFlowTransaction\n\n'
             'def reverse(db, account_id):\n'
             '    dispatch(ReverseCashFlowTransaction(account_id=account_id), db)\n'),
            # 别的模块的同名函数不属本判据
            ("backend/routers/probe_other.py",
             'from services.ledger_view import post_journal_view\n\n'
             'def f(db):\n'
             '    return post_journal_view(db)\n'),
        ],
    ),
    "G-52": (
        [
            # 导入期建会话：与同进程其它层的类级整表重建错位（#257 的缺陷形状）
            ("tests/e2e/demo.py", 'db = SessionLocal()\n\n\ndef test_demo():\n    assert 1\n'),
            # 导入期建库：init_db 会整表建结构与迁移
            ("tests/e2e/demo.py", 'init_db()\n\n\ndef test_demo():\n    assert 1\n'),
            # 导入期建账：账本身份也是写库
            ("tests/e2e/demo.py", '_ensure_account_identity()\n\n\ndef test_demo():\n    assert 1\n'),
            # 把会话工厂按名字绑进模块作用域：绑的是导入期那份工厂
            ("tests/integration/demo.py", 'from database import SessionLocal\n\nACCOUNT = SessionLocal().query(Model).first()\n'),
        ],
        [
            # 搬进夹具（函数体）属调用时执行，不是导入期
            ("tests/e2e/demo.py", 'def _bootstrap():\n    db = SessionLocal()\n    return db\n\n\ndef test_demo():\n    assert 1\n'),
            # 调用时解析：database.SessionLocal() 不绑名字，换库后跟着走
            ("tests/e2e/demo.py", 'import database\n\n\ndef test_demo():\n    db = database.SessionLocal()\n    assert db\n'),
            # conftest 的独立临时 engine 工装：指向内存库，不写共享库
            ("tests/integration/conftest.py", 'from sqlalchemy import create_engine\n\n_temp_engine = create_engine("sqlite:///:memory:")\n'),
        ],
    ),
    "G-55": (
        [
            # 退货模块里用平均成本顶替原 StockMove 快照（AS-11 prohibited 第 1 条）
            ("backend/commands/orders/_sale.py",
             "class ReturnSaleOrderHandler:\n    def handle(self, inv):\n        return inv.average_cost_l4 * 2\n"),
            # 用 original.unit_cost 而非 total_cost/quantity（prohibited 第 2 条）
            ("backend/commands/orders/_purchase.py",
             "class ReturnPurchaseOrderHandler:\n    def handle(self, original):\n        return original.unit_cost * 2\n"),
        ],
        [
            # 正确形状：原 StockMove.total_cost_l2 / quantity × 退货数量
            ("backend/commands/orders/_sale.py",
             "class ReturnSaleOrderHandler:\n    def handle(self, move, qty):\n"
             "        return move.total_cost_l2 / move.quantity_l1 * qty\n"),
            # 非退货模块里的 average_cost_l4 不属本判据（射程按路径形状）
            ("backend/engine_inventory.py",
             "def cost(inv):\n    return inv.average_cost_l4\n"),
        ],
    ),
    "G-56": (
        [
            # 申报路径硬编码税率参与乘法
            ("backend/engine_tax.py",
             "def calculate_vat(rev):\n    return rev * Decimal(\"0.13\")\n"),
            # 申报路径直读当前身份快照
            ("backend/engine_tax.py",
             "def calculate_vat(account):\n    return account.taxpayer_type_l3\n"),
        ],
        [
            # 政策事实作税率：不硬编码
            ("backend/engine_tax.py",
             "def calculate_vat(rev, facts):\n    return rev * facts.standard_rate\n"),
            # TaxpayerTypeHistory 按业务日期解析：正确来源
            ("backend/engine_tax.py",
             "def calculate_vat(rows):\n    return rows[0].taxpayer_type_l3\n"),
        ],
    ),
    "G-57": (
        [
            # 库存调整 reason 可空
            ("backend/schemas/order.py",
             "class InventoryAdjust(BaseModel):\n    reason: Optional[str] = None\n"),
            # 带默认值同样违反「空着的去向由必填决定」
            ("backend/schemas/order.py",
             "class StockAdjustmentCreate(BaseModel):\n    reason: str = \"\"\n"),
        ],
        [
            # 必填：无默认
            ("backend/schemas/order.py",
             "class InventoryAdjust(BaseModel):\n    reason: str\n"),
            # 必填：Field(...) 首参是省略号
            ("backend/schemas/order.py",
             "class InventoryAdjustCreate(BaseModel):\n    reason: str = Field(..., description=\"原因\")\n"),
        ],
    ),
    "G-58": (
        [
            # 不写 rounding：吃 Python 默认 ROUND_HALF_EVEN，与金额池 HALF_UP 两套舍入
            ("backend/routers/probe.py",
             "def f(x):\n    return x.quantize(Q2)\n"),
            # 精度量子是字面量时同样要写 rounding
            ("backend/services/probe.py",
             "def f(x):\n    return x.quantize(Decimal(\"0.01\"))\n"),
        ],
        [
            # 显式写了 rounding：金额池具名口径
            ("backend/routers/probe.py",
             "def f(x):\n    return x.quantize(Q2, rounding=ROUND_HALF_UP)\n"),
            # 非 quantize 调用不在射程
            ("backend/routers/probe.py",
             "def f(x):\n    return round(x)\n"),
        ],
    ),
    "G-59": (
        [
            # legacy 生成器被重新 import
            ("backend/services/probe.py",
             "from crud.finance import generate_balance_sheet\n"),
            # 已删枚举成员直接构造复活
            ("backend/reports/probe.py",
             "def f(src):\n    return src.formula == Formula.OPENING_FALLBACK\n"),
        ],
        [
            # 统一读入口
            ("backend/services/probe.py",
             "from services.report_statements import read_balance_sheet\n"),
            # 注释里提历史函数名不算复活（AST 只认标识符）
            ("backend/services/probe.py",
             "# 历史上 generate_balance_sheet 在这里\nVALUE = 1\n"),
        ],
    ),
    "G-54": (
        [
            # 五种落点各一条：0 是金额值不是空值
            ("backend/engine_journal.py",
             'def build(source):\n    return Decimal(str(source.get("tax_amount", 0)))\n'),
            ("backend/commands/orders/_sale.py",
             "def total(order):\n    return order.tax_amount_l1 or 0\n"),
            ("backend/services/demo.py",
             'def cost(item):\n    shown = item.amount_with_tax_l1 if item.amount_with_tax_l1 is not None else Decimal("0")\n'
             '    return shown\n'),
            ("backend/engine_fixed_asset.py",
             "def disposal(disposal_price=0):\n    return disposal_price\n"),
            ("backend/models.py",
             'class Order(Base):\n    total = Column(Numeric(12, 2), default=Decimal("0"))\n'),
        ],
        [
            # 真·空值默认：保持「没有值」本身，不宣称数值
            ("backend/engine_journal.py",
             'def build(source):\n    return source.get("tax_amount", None)\n'),
            ("backend/crud/finance/cash_flow.py",
             'def row(cf_items):\n    return cf_items.get("CF01", "")\n'),
            # 落向另一个金额真相源字段：入参回退，方向相反属合法（§2.9）
            ("backend/commands/orders/_sale.py",
             "def total(order, fallback):\n    return order.tax_amount_l1 or fallback\n"),
            # 聚合初值：sum(..., Decimal('0')) 是求和的真实 0，不是缺值兜底
            ("backend/services/demo.py",
             "def total(rows):\n    return sum((r.amount_l1 for r in rows), Decimal('0'))\n"),
            # 布尔真相源由 G-40 布尔档管，本档只看金额/数量字段
            ("backend/services/demo.py",
             "def post(item):\n    return item.get('track_inventory', 0)\n"),
            # 政策判定型三元：enable_vat 来自 input_vat_deductible()，
            # False 是「明确不可抵扣」的结论而非缺值（#394）
            ("backend/commands/orders/_purchase.py",
             "def ret(allocation, enable_vat_deduction):\n"
             "    tax = allocation.current_tax if enable_vat_deduction else Decimal('0')\n"
             "    return tax\n"),
            # 被后续显式拒绝兜住：赋值后紧邻 if <= 0: raise，0 走不到记账路径（#394）
            ("backend/commands/product_commands.py",
             "def price(cmd):\n"
             "    unit_price = Decimal(str(cmd.purchase_price or '0'))\n"
             "    if unit_price <= 0:\n"
             "        raise ValueError('期初库存必须有成本')\n"
             "    return unit_price\n"),
        ],
    ),
}


def _scan_rule(rule_id: str, rel: str, source: str) -> list[rules.Violation]:
    if rel.endswith(".py"):
        return rules.scan_python_source(rel, source, [rule_id])
    return rules.scan_javascript_source(rel, source, [rule_id])


# G-27 是跨文件规则：样例必须成组给（单个文件内同体不报）。
CROSS_FILE_SAMPLES: dict[str, tuple[list[list[tuple[str, str]]], list[list[tuple[str, str]]]]] = {
    "G-27": (
        [
            [
                (
                    "tests/unit/test_demo_a.py",
                    'def test_create_product():\n    payload = {"name": "测试商品", "quantity": 2}\n'
                    '    response = client.post("/api/products", json=payload)\n'
                    '    assert response.status_code == 200\n'
                    '    assert response.json()["name"] == "测试商品"\n',
                ),
                (
                    "tests/integration/test_demo_b.py",
                    '"""另一份复制"""\n'
                    'def test_create_product():\n    payload = {"name": "测试商品", "quantity": 2}\n'
                    '    response = client.post("/api/products", json=payload)\n'
                    '    assert response.status_code == 200\n'
                    '    assert response.json()["name"] == "测试商品"\n',
                ),
            ],
            # 只改名变量的复制也要能识别（参数名、局部变量名不同，正文同体）
            [
                (
                    "tests/unit/test_demo_g.py",
                    'def test_create_product(session):\n    payload = {"name": "测试商品", "quantity": 2}\n'
                    '    response = session.post("/api/products", json=payload)\n'
                    '    assert response.status_code == 200\n'
                    '    assert response.json()["name"] == "测试商品"\n',
                ),
                (
                    "tests/integration/test_demo_h.py",
                    'def test_create_product(db):\n    body = {"name": "测试商品", "quantity": 2}\n'
                    '    resp = db.post("/api/products", json=body)\n'
                    '    assert resp.status_code == 200\n'
                    '    assert resp.json()["name"] == "测试商品"\n',
                ),
            ],
        ],
        [
            # 单个文件内同体不算跨文件重复。
            [
                (
                    "tests/unit/test_demo_single.py",
                    'def test_a():\n    payload = {"name": "测试商品", "quantity": 2}\n'
                    '    response = client.post("/api/products", json=payload)\n'
                    '    assert response.status_code == 200\n',
                ),
            ],
            # 正文不同：同名但断言不同，属于分层互补。
            [
                (
                    "tests/unit/test_demo_c.py",
                    'def test_list():\n    payload = {"name": "测试商品", "quantity": 2}\n'
                    '    assert payload["quantity"] == 2\n',
                ),
                (
                    "tests/integration/test_demo_d.py",
                    'def test_list():\n    response = client.get("/api/products?page=1")\n'
                    '    assert response.status_code == 200\n    assert len(response.json()["items"]) <= 10\n',
                ),
            ],
            # 正文过短：一行断言不报，避免误伤。
            [
                ("tests/unit/test_demo_e.py", "def test_flag():\n    assert 1 + 1 == 2\n"),
                ("tests/integration/test_demo_f.py", "def test_flag():\n    assert 1 + 1 == 2\n"),
            ],
        ],
    ),
    "G-30": (
        [
            # 跨文件同名模块级测试：近似重复高危信号（#120 R-1 的 7 对同名形态）
            [
                ("tests/unit/test_demo_a.py", "def test_create_success(client):\n    resp = client.post('/api/x', json={'qty': 3})\n    assert resp.status_code == 200\n"),
                ("tests/transaction/test_demo_b.py", "def test_create_success(client):\n    resp = client.post('/api/x', json={'qty': 5})\n    assert resp.status_code == 200\n"),
            ],
        ],
        [
            # 不同名不报
            [
                ("tests/unit/test_demo_a.py", "def test_create_success(client):\n    resp = client.post('/api/x', json={'qty': 3})\n    assert resp.status_code == 200\n"),
                ("tests/transaction/test_demo_b.py", "def test_create_via_api(client):\n    resp = client.post('/api/x', json={'qty': 5})\n    assert resp.status_code == 200\n"),
            ],
            # 类内同名方法是正常组织，不在检测范围
            [
                ("tests/unit/test_demo_a.py", "class TestX:\n    def test_run(self):\n        assert 1 + 1 == 2\n"),
                ("tests/transaction/test_demo_b.py", "class TestY:\n    def test_run(self):\n        assert 2 + 2 == 4\n"),
            ],
        ],
    ),
}


def _scan_cross_rule(rule_id: str, sources: list[tuple[str, str]]) -> list[rules.Violation]:
    return [violation for violation in rules.scan_sources(sources) if violation.rule == rule_id]


def test_g27_identical_bodies_across_files_are_flagged():
    for sources in CROSS_FILE_SAMPLES["G-27"][0]:
        problems = _scan_cross_rule("G-27", sources)
        assert {violation.path for violation in problems} == {rel for rel, _ in sources}, (
            f"同体测试必须在组内每个文件都报红（含只改文档字符串、只改变量名的复制）：{sources}"
        )


def test_g27_distinct_short_or_single_file_bodies_are_clean():
    for sources in CROSS_FILE_SAMPLES["G-27"][1]:
        assert not _scan_cross_rule("G-27", sources), f"G-27 好样例误报：{sources}"


def test_g30_cross_file_duplicate_names_are_flagged():
    for sources in CROSS_FILE_SAMPLES["G-30"][0]:
        problems = _scan_cross_rule("G-30", sources)
        paths = {violation.path for violation in problems}
        assert paths == {" vs ".join(sorted(rel for rel, _ in sources))}, (
            f"跨文件同名测试必须成对报红：{sources}\n实际：{paths}"
        )


def test_g30_distinct_or_class_scoped_names_are_clean():
    for sources in CROSS_FILE_SAMPLES["G-30"][1]:
        assert not _scan_cross_rule("G-30", sources), f"G-30 好样例误报：{sources}"


@pytest.mark.parametrize("source, expected", [
    # 列引用写法（唯一合法写法）：首参是属性链，拼回 "Model.field" 这个键
    ("@reads(Product.purchase_price_l3)\ndef f():\n    pass\n", "Product.purchase_price_l3"),
    ("@writes(Product.sale_price_l3)\ndef f():\n    pass\n", "Product.sale_price_l3"),
    # 旧字符串写法已在 #207 从 lineage 接口删除：解析器不再认它，
    # 免得有人把非法声明当成合法特许（结构锁见 tests/invariants/test_lineage_column_ref.py）
    ('@reads("Product.purchase_price_l3", tier=TIER_L3, source="policy")\ndef f():\n    pass\n',
     None),
    # 非列引用（函数调用/下标/局部变量）不参与派生，别把无关名字喂进特许集
    ("@reads(get_field(\"Product.purchase_price_l3\"))\ndef f():\n    pass\n", None),
    ("@reads(config[Product.purchase_price_l3])\ndef f():\n    pass\n", None),
])
def test_g38_lineage_declaration_path_reads_column_references(source, expected):
    """G-38 特许集从声明派生：解析器只认列引用首参（#204 引入，#207 收缩到这一种）"""
    tree = ast.parse(source)
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id in rules._LINEAGE_DECLARATIONS)
    assert rules._lineage_declaration_path(call.args[0]) == expected


def test_g38_column_reference_declaration_is_not_read_as_access():
    """列引用声明自身不算读取：skip 集要收整棵首参子树，不然声明会把自己判成违规"""
    tree = ast.parse("@reads(Product.purchase_price_l3)\ndef f():\n    pass\n")
    skipped = rules._lineage_decorator_node_ids(tree)
    attributes = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
    assert attributes, "样例里应该有属性链"
    assert all(id(node) in skipped for node in attributes), (
        "装饰器首参的属性节点没进 skip 集，声明会被当成读取")


def test_g36_column_reference_declaration_exempts_only_the_declaration():
    """G-36 的声明豁免只盖首参：同函数里的业务直读照报，且报的是函数体那一行（#206）。

    判据若退化成整文件/前缀跳过，这条用例的期望行号会变成两条或零条。
    """
    source = ('from lineage import reads\n\n'
              '@reads(Account.taxpayer_type_l3)\n'
              'def tax(account):\n'
              '    return account.taxpayer_type_l3 == "general"\n')
    violations = [v for v in _scan_rule("G-36", "backend/routers/demo.py", source)
                  if v.rule == "G-36"]
    assert [v.line for v in violations] == [5], (
        "豁免范围漂了（声明行不该报，函数体直读必须报）："
        + "\n".join(v.render() for v in violations))


def test_every_meta_rule_has_samples():
    covered = set(SAMPLES) | set(CROSS_FILE_SAMPLES)
    assert set(rules.RULE_META) == covered, (
        f"规则目录与样例不一致：缺 {set(rules.RULE_META) - covered}，多 {covered - set(rules.RULE_META)}"
    )


def test_every_landed_rule_has_bad_and_good_samples():
    landed = set(rules.PYTHON_DETECTORS) | set(rules.JS_DETECTORS)
    assert landed == set(SAMPLES), f"样例与已落地规则不一致：缺 {landed - set(SAMPLES)}，多 {set(SAMPLES) - landed}"
    for rule_id, (bad, good) in SAMPLES.items():
        assert bad, f"{rule_id} 缺坏样例"
        assert good, f"{rule_id} 缺好样例"


def _register_rule_ids() -> set[str]:
    """冻结清单占用的判据号：计数层（G-44~G-46）+ 条目层（G-47~G-48）。"""
    return set(rules_data_trust.COUNT_RULES) | set(rules_data_trust.ITEM_RULES)


def _rule_id_collisions_with_register(registered: set[str]) -> list[str]:
    return sorted(registered & _register_rule_ids())


def test_rule_ids_are_disjoint_from_freeze_register():
    """护栏家族的编号是一个池：rules.py 目录与冻结清单的计数/条目层不得同号。

    两套注册互不相见（冻结清单故意不进 PYTHON_DETECTORS），同号没有任何现有断言
    会抓；同号会让报出来的语义与在册条目对不上（#193 一条文案担两种语义的同族）。
    """
    assert not _rule_id_collisions_with_register(set(rules.RULE_META)), (
        f"判据编号与冻结清单占用号冲突："
        f"{sorted(set(rules.RULE_META) & _register_rule_ids())}"
    )


def test_rule_id_collision_check_bites():
    """负对照：G-47 已被「金额缺值取 0」占用，拿它当新判据号必须报冲突。"""
    assert _rule_id_collisions_with_register({"G-47"}) == ["G-47"]


def test_g49_balance_check_exemption_is_by_shape_not_by_blindness():
    """校验式豁免要按形状成立，且去掉形状后必须判红——不靠判据对该文件失明。

    原报告 §8.1 硬约束 6 要求校验式留在读侧；编排会话 2026-11-05 批准它复用符号池
    （`abs(signed_by_side(...))`），因为该条关心的是位置而不是「不得复用定号函数」。
    两种校验形状都不判；把 abs 摘掉、同一个减法变成产出带号金额的形状就必须判。
    """
    pooled = ('from domain.ledger_sign import signed_by_side\n\n'
              'def check(debit, credit):\n'
              '    return abs(signed_by_side(debit, credit, "net")) > TOLERANCE\n')
    inline = 'def check(debit, credit):\n    return abs(debit - credit) > TOLERANCE\n'
    naked = 'def check(debit, credit):\n    return debit - credit > TOLERANCE\n'
    for name, source in (("校验式调符号池", pooled), ("校验式内联 abs", inline)):
        hit = [v for v in _scan_rule("G-49", "backend/rules/runtime_checks.py", source)
               if v.rule == "G-49"]
        assert not hit, f"{name} 被误判：{[v.render() for v in hit]}"
    hit = [v for v in _scan_rule("G-49", "backend/rules/runtime_checks.py", naked)
           if v.rule == "G-49"]
    assert hit, "去掉 abs 的同一表达式没判红：豁免不是按形状成立，而是判据对该形状失明"


def test_g50_verifies_exemption_is_by_shape_not_by_blindness():
    """G-50 的 `# @verifies:` 豁免按形状成立：只盖标注函数、只盖减法。

    四个面成对钉死（对齐 financial_reports.py:36 的落地形状）：
    ① 标注函数内的减法不判；② 同一表达式改成乘法必须红（校验不产出新金额，
    乘除出现即是在派生）；③ 摘掉标注必须红；④ 同一文件里未标注的另一个函数
    必须红且行号精确——豁免若退化成整文件失明，④ 的期望行号就变成零条。
    """
    annotated = ('def check(amount_l1, tax_amount_l1):\n'
                 '    # @verifies: 平衡校验只取差值读数，不派生新金额。\n'
                 '    return amount_l1 - tax_amount_l1\n')
    annotated_mult = annotated.replace('amount_l1 - tax_amount_l1', 'amount_l1 * tax_amount_l1')
    naked = ('def check(amount_l1, tax_amount_l1):\n'
             '    return amount_l1 - tax_amount_l1\n')
    hit = [v for v in _scan_rule("G-50", "backend/routers/financial_reports.py", annotated)
           if v.rule == "G-50"]
    assert not hit, f"@verifies 标注内的减法被误判：{[v.render() for v in hit]}"
    hit = [v for v in _scan_rule("G-50", "backend/routers/financial_reports.py", annotated_mult)
           if v.rule == "G-50"]
    assert [v.line for v in hit] == [3], f"标注函数内的乘法没判红（只应豁免减法）：{[v.render() for v in hit]}"
    hit = [v for v in _scan_rule("G-50", "backend/routers/financial_reports.py", naked)
           if v.rule == "G-50"]
    assert hit, "摘掉标注的同一减法没判红：豁免不是按形状成立"
    both = annotated + "\n\n" + naked
    hit = [v for v in _scan_rule("G-50", "backend/routers/financial_reports.py", both)
           if v.rule == "G-50"]
    assert [v.line for v in hit] == [7], (
        "豁免范围漂了（标注函数不该报，同文件未标注函数必须报且只报函数体那一行）："
        + "\n".join(v.render() for v in hit))


def test_g50_debit_credit_pair_is_g49_territory():
    """借贷字段成对相减属符号池 G-49 射程：G-50 不重复判（归属边界，不是豁免）。

    两面都要钉：G-49 对裸名形状红、G-50 对它绿；helper 包裹的
    `_d(debit) - _d(credit)` 同属借贷定号减法，G-50 同样不判。
    """
    for src in ('def net(line):\n    return line.debit - line.credit\n',
                'def net2(debit, credit):\n    return _d(debit) - _d(credit)\n'):
        g50 = [v for v in _scan_rule("G-50", "backend/routers/demo.py", src) if v.rule == "G-50"]
        assert not g50, f"借贷成对相减不该由 G-50 判：{[v.render() for v in g50]}"
    plain = 'def net(line):\n    return line.debit - line.credit\n'
    g49 = [v for v in _scan_rule("G-49", "backend/routers/demo.py", plain) if v.rule == "G-49"]
    assert g49, "借贷定号减法必须仍由 G-49 判红（归属性对照）"


# G-52 的缺口登记必须查得回原表：登记项在源文件里找不到同名调用就红（否则它会退化成
# 第二张 allowlist）。这里用临时目录造一份「登记项还在」与「登记项已消失」的正反对照。
def test_g52_registered_gap_must_be_resolvable(tmp_path, monkeypatch):
    """缺口登记项查得回源文件 → 绿；源文件里已经查不到 → 红并要求删登记。"""
    probe = tmp_path / "tests" / "conftest.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("workspace.ensure_workspace()\n", encoding="utf-8")
    monkeypatch.setattr(rules, "_G52_IMPORT_TIME_GAPS",
                        {("tests/conftest.py", "ensure_workspace"):
                         ("本进程自建私有工作区目录", "docs/规范/测试规范.md", "2027-03-31")})
    assert not rules.g52_unresolvable_gaps(tmp_path)

    probe.write_text("def setup():\n    workspace.ensure_workspace()\n", encoding="utf-8")
    problems = rules.g52_unresolvable_gaps(tmp_path)
    assert problems and "查不到同名调用" in problems[0], problems


def test_g52_registered_gap_requires_reason_and_expires(tmp_path, monkeypatch):
    """登记项缺 reason/doc_ref/expires 一律红：登记必须带理由与自过期。"""
    probe = tmp_path / "tests" / "conftest.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("workspace.ensure_workspace()\n", encoding="utf-8")
    monkeypatch.setattr(rules, "_G52_IMPORT_TIME_GAPS",
                        {("tests/conftest.py", "ensure_workspace"): ("", "", "")})
    problems = rules.g52_unresolvable_gaps(tmp_path)
    assert problems and "reason/doc_ref/expires" in problems[0], problems


# G-51 的样本语句放模块级：判据按「函数内摘除有没有在同一函数内装回」判，
# 本文件只是拼装这些片段，不该被自己钉的形状判中（SAMPLES 同样在模块级）。
_G51_DISARM_ACCOUNT_LINES = 'db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_account_move_lines"))'
_G51_DISARM_STOCK_MOVES = 'db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_stock_moves"))'
_G51_INSTALL = "run_immutable_triggers(db.bind)"


def test_g51_pairing_is_positional_not_anywhere_in_function():
    """恢复动作必须在摘除**之后**出现才算成对：函数开头那次安装是 setup，不是 restore。

    同一份摘除，安装挪到摘除前必须红、挪到摘除后必须绿——钉的是顺序，
    不是「函数里出现过安装」。另两条边界同批钉：非账本防线的触发器不判、
    finally 里的恢复属成对。
    """
    disarm = f"    {_G51_DISARM_ACCOUNT_LINES}\n"
    install = f"    {_G51_INSTALL}\n"
    rel = "tests/invariants/demo.py"

    installed_first = f"def t(db):\n{install}{disarm}    assert 1\n"
    hits = _scan_rule("G-51", rel, installed_first)
    assert hits, f"安装出现在摘除之前，属只摘不装，必须判红：{[v.render() for v in hits] if hits else '无'}"

    restored_last = f"def t(db):\n{disarm}    assert 1\n{install}"
    assert not _scan_rule("G-51", rel, restored_last), "摘完在同一函数装回，属成对，必须绿"

    finally_src = (f"def t(db):\n    try:\n        {_G51_DISARM_STOCK_MOVES}\n"
                   f"    finally:\n        {_G51_INSTALL}\n")
    assert not _scan_rule("G-51", "tests/integration/demo.py", finally_src), "finally 恢复属成对"

    other_trigger = ('def t(db):\n    db.execute(text("DROP TRIGGER IF EXISTS trg_audit_row_stamp"))\n')
    assert not _scan_rule("G-51", "tests/integration/demo.py", other_trigger), "非账本防线触发器不属本判据"

    assert not _scan_rule("G-51", rel, "def t(db):\n    assert 1\n"), "没有摘除动作不应产生命中（判据不永红）"


def test_bad_samples_are_flagged():
    for rule_id, (bad_samples, _) in SAMPLES.items():
        for rel, source in bad_samples:
            problems = _scan_rule(rule_id, rel, source)
            hit = [v for v in problems if v.rule == rule_id]
            assert hit, f"{rule_id} 坏样例未报红：{rel}\n{source}\n实际输出：{[v.render() for v in problems]}"


def test_good_samples_are_clean():
    for rule_id, (_, good_samples) in SAMPLES.items():
        for rel, source in good_samples:
            problems = [v for v in _scan_rule(rule_id, rel, source) if v.rule == rule_id]
            assert not problems, f"{rule_id} 好样例误报：{[v.render() for v in problems]}"


def test_g54_is_wired_into_scoped_rules():
    """G-54 必须真的在扫描范围里（#394）——写了不跑的判据等于没有执法。

    这条钉住「接入状态」本身：把 `python_money_zero_default` 从 SCOPED_RULES
    摘掉，本用例立刻红。同时钉住射程是写路径，不是全 backend（读路径 117 处
    属 #250，接入会让门禁红一片）。
    """
    assert "python_money_zero_default" in rules.SCOPED_RULES, (
        "G-54 的作用域没接进 SCOPED_RULES：检测器存在但从不执行")
    assert "G-54" in rules.SCOPED_RULES["python_money_zero_default"]

    scope = rules.SCOPES["python_money_zero_default"]
    dirs = {inc[0] for inc in scope.includes}
    # 写路径必须在射程内
    assert "backend/commands" in dirs
    assert "backend/policy" in dirs
    assert "backend" in dirs  # 单文件（engine_*）
    # 读路径不该在射程内（models 列默认属 #250）
    assert "backend/rules" not in dirs
    assert "backend/routers" not in dirs


def test_g54_sanction_registry_is_resolvable_and_self_expiring():
    """G-54 豁免登记必须查得回源文件、理由齐全、条目只减不增（#394）。"""
    problems = rules.g54_sanction_problems(REPO_ROOT)
    assert not problems, "G-54 豁免登记不变量红灯：\n" + "\n".join(problems)

    # 棘轮：条目数不得超过上限
    assert len(rules._G54_SANCTIONS) <= rules._G54_SANCTION_RATCHET_MAX

    # 每条都要能查回源文件里的字段名
    for entry in rules._G54_SANCTIONS:
        source = (REPO_ROOT / entry.path).read_text(encoding="utf-8")
        assert entry.key in source, (
            f"豁免登记 {entry.path}:{entry.key} 在源文件里查不到，违规已消失，请删除条目")


def test_g54_real_directory_scan_is_clean():
    """G-54 接入后真实目录扫描必须 0 违规（不允许靠基线吞红）。"""
    found = rules.scan_repo(REPO_ROOT)
    g54 = [v for v in found if v.rule == "G-54"]
    assert not g54, "G-54 真实目录扫描有未豁免违规：\n" + "\n".join(
        v.render() for v in g54[:10])


def test_g54_policy_ternary_and_guarded_rejection_not_flagged():
    """两类合法形态必须不报（#394）：政策判定三元、被后续显式拒绝兜住。

    与 SAMPLES 里的好样例互为印证：这里直接调检测器，确保新增的豁免分支生效。
    """
    cases = [
        # 政策判定三元
        ("backend/commands/orders/_purchase.py",
         "def f(allocation, enable_vat_deduction):\n"
         "    tax = allocation.current_tax if enable_vat_deduction else Decimal('0')\n"
         "    return tax\n"),
        # 被后续显式拒绝兜住
        ("backend/commands/product_commands.py",
         "def f(cmd):\n"
         "    unit_price = Decimal(str(cmd.purchase_price or '0'))\n"
         "    if unit_price <= 0:\n"
         "        raise ValueError('必须有成本')\n"
         "    return unit_price\n"),
    ]
    for rel, source in cases:
        hits = [v for v in _scan_rule("G-54", rel, source) if v.rule == "G-54"]
        assert not hits, f"合法形态被误报：{rel} -> {[v.render() for v in hits]}"


def test_g54_guarded_rejection_requires_actual_rejection():
    """「被兜住」不能空口认领：赋值后面没有 raise 时仍要报（破坏自检）。"""
    source = (
        "def f(cmd):\n"
        "    unit_price = Decimal(str(cmd.purchase_price or '0'))\n"
        "    return unit_price\n"   # 没有拒绝
    )
    hits = [v for v in _scan_rule("G-54", "backend/commands/product_commands.py", source)
            if v.rule == "G-54"]
    assert hits, "赋值后没有显式拒绝却未报红：豁免条件被放宽了"


def test_g54_guarded_rejection_requires_raise_not_just_if():
    """有 if 但没有 raise/return 不算兜住（#394 破坏自检发现的缺口）。

    变异「去掉 raise 检查、只判断有没有 if」曾让整套用例保持绿——因为原用例只覆盖了
    「完全没 if」的情形。这条补上「有 if 但只是分支赋值」的形态：0 仍会走到记账路径。
    """
    source = (
        "def f(cmd):\n"
        "    unit_price = Decimal(str(cmd.purchase_price or '0'))\n"
        "    if unit_price > 100:\n"
        "        unit_price = unit_price.quantize(Decimal('0.01'))\n"   # 有 if，但没有拒绝
        "    return unit_price\n"
    )
    hits = [v for v in _scan_rule("G-54", "backend/commands/product_commands.py", source)
            if v.rule == "G-54"]
    assert hits, "赋值后只有普通 if 分支、没有 raise/return 拒绝，却未报红：豁免条件被放宽了"


def test_g54_guarded_rejection_accepts_return_rejection():
    """return 形式的拒绝也算兜住（如 `if x is None: return None`）。"""
    source = (
        "def f(cmd):\n"
        "    amount = Decimal(str(cmd.amount or '0'))\n"
        "    if amount <= 0:\n"
        "        return None\n"
        "    return amount\n"
    )
    hits = [v for v in _scan_rule("G-54", "backend/commands/product_commands.py", source)
            if v.rule == "G-54"]
    assert not hits, f"return 形式的拒绝未被认作兜住：{[v.render() for v in hits]}"


def test_g40_sanction_registry_is_resolvable_and_self_expiring(monkeypatch):
    """键集已统一；生产欠账登记仍必须查得回、自过期。"""
    assert not rules.g40_sanction_problems(REPO_ROOT), (
        "G-40 豁免登记不变量红灯（豁免不得静默注销）：\n"
        + "\n".join(rules.g40_sanction_problems(REPO_ROOT)))


def test_g40_retired_default_does_not_restore_any_production_sanction():
    """生产的已修缺陷不能再获豁免；唯一登记清零后棘轮不随意增长。"""
    assert not rules._G40_DEFAULT_SANCTIONS
    assert rules._G40_SANCTION_RATCHET_MAX == 0
    assert not rules._g40_sanction_pairs()
    rel = "backend/crud/base.py"
    source = 'def create_account(db, *, taxpayer_type="small_scale"):\n    pass\n'
    hits = list(rules._detect_g40(rel, ast.parse(source)))
    assert len(hits) == 1
    assert hits[0].reason == "business_literal_default_parameter"


def test_g40_sanction_registry_mutations_after_retirement(monkeypatch, tmp_path):
    """无生产欠账后仍逐条实证查得回、完整理由、棘轮、过期四项，不能靠旧生产登记造夹具。"""
    rel = "backend/crud/synthetic_default.py"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text('def create_account(db, *, taxpayer_type="small_scale"):\n    pass\n',
                    encoding="utf-8")
    entry = rules.SanctionEntry(rel, "taxpayer_type", "default_parameter", "#244",
                               "合成变异测试的明确欠账", rules._S2_9, "2026-12-31")
    before_expiry = date(2026, 12, 30)
    monkeypatch.setattr(rules, "_G40_DEFAULT_SANCTIONS", (entry,))
    # 真实生产棘轮已经归零。孤立的合成登记即使查得回也不能越过零上限。
    monkeypatch.setattr(rules, "_G40_KEY_SET_GAP", ())
    problems = rules.g40_sanction_problems(tmp_path, today=before_expiry)
    assert len(problems) == 1 and "超过棘轮上限" in problems[0], problems
    # 仅在合成探针用一条既有登记的夹具，证明原判据各分支仍可真正触发。
    monkeypatch.setattr(rules, "_G40_SANCTION_RATCHET_MAX", 1)
    assert not rules.g40_sanction_problems(tmp_path, today=before_expiry)

    with pytest.raises(ValueError, match="缺理由"):
        rules.SanctionEntry(rel, "taxpayer_type", "default_parameter",
                            "#241", "   ", rules._S2_9, "2026-12-31")
    blank = SimpleNamespace(path=entry.path, key=entry.key, shape=entry.shape,
                            ticket="#241", reason="", doc_ref="", expires="")
    monkeypatch.setattr(rules, "_G40_DEFAULT_SANCTIONS", (blank,))
    problems = rules.g40_sanction_problems(tmp_path, today=before_expiry)
    assert problems and "reason/doc_ref/expires 必须齐全" in problems[0], problems

    vanished = replace(entry, key="payment_method")
    monkeypatch.setattr(rules, "_G40_DEFAULT_SANCTIONS", (vanished,))
    problems = rules.g40_sanction_problems(tmp_path, today=before_expiry)
    assert problems and "已查不到" in problems[0], problems

    monkeypatch.setattr(rules, "_G40_DEFAULT_SANCTIONS", (entry, entry))
    problems = rules.g40_sanction_problems(tmp_path, today=before_expiry)
    assert problems and "超过棘轮上限" in problems[0], problems

    monkeypatch.setattr(rules, "_G40_DEFAULT_SANCTIONS", (entry,))
    expired_day = date.fromisoformat(entry.expires) + timedelta(days=1)
    problems = rules.g40_sanction_problems(tmp_path, today=expired_day)
    assert len(problems) == 1 and "到期" in problems[0], problems


def test_audit_business_value_defaults_script_counts_and_lists(monkeypatch):
    """取数入口脚本落仓（#244）：三项计数可重跑、默认零写操作、正对照必须列出注入的猜值。

    正对照注入一个 `source.get('payment_method', 'company')`，脚本必须列出并判成业务值；
    反对照把默认值换成真·空值（None），必须不再判成业务值——成对证明脚本按默认值判、
    不是按形状判。样例走内存源码（sites_from_source），不往仓库目录里落临时文件：
    并发的其它扫描会把刚落盘又删掉的文件读成「文件不存在」。
    """
    audit = REPO_ROOT / 'scripts' / 'audit_business_value_defaults.py'
    assert audit.is_file(), '取数入口脚本未落仓：scripts/audit_business_value_defaults.py'
    source = audit.read_text(encoding='utf-8')
    for forbidden in ('write_text(', 'shutil.', 'os.remove', 'open('):
        assert forbidden not in source, (
            f'取数入口脚本必须是只读的，不允许出现 {forbidden!r}（默认零写操作）')

    spec = importlib.util.spec_from_file_location('audit_bvd', audit)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    positive = ("def build(source):\n"
                "    return {'taxpayer_type': source.get('taxpayer_type', 'small_scale')}\n")
    negative = ("def build(source):\n"
                "    return {'taxpayer_type': source.get('taxpayer_type', None)}\n")
    # 真实欠账已经烧尽：同一形状正式不再命中任何豁免位。
    rel = 'backend/crud/synthetic_default.py'
    assert module.three_counts(module.sites_from_source(rel, positive))['hit_call_sites'] == 0
    # 仅使用合成登记投影验证三档计数，不能恢复生产豁免。
    monkeypatch.setattr(rules, "_g40_sanction_pairs",
                        lambda: frozenset({(rel, "taxpayer_type")}))

    pos_sites = module.sites_from_source(rel, positive)
    neg_sites = module.sites_from_source(rel, negative)
    assert [(s['key'], s['default'], s['business_default']) for s in pos_sites] == [
        ('taxpayer_type', "'small_scale'", "'small_scale'")], pos_sites
    assert [(s['key'], s['default'], s['business_default']) for s in neg_sites] == [
        ('taxpayer_type', 'None', None)], neg_sites

    pos_counts = module.three_counts(pos_sites)
    neg_counts = module.three_counts(neg_sites)
    # 同一形状、同一豁免位：命中数相同（都算「落在豁免表上」），业务值判定不同
    assert pos_counts['hit_call_sites'] == neg_counts['hit_call_sites'] == 1, (
        pos_counts, neg_counts)
    assert pos_counts['business_value_call_sites'] == 1, pos_counts
    assert neg_counts['business_value_call_sites'] == 0, neg_counts


def _historic_g40_key_gap():
    return rules.SanctionEntry("*", "*", "key_set_divergence", "#244",
        "历史窄键入口差异，已收回统一判据", rules._S2_9, "2026-12-31")


def test_g40_key_set_gap_registry_expires_when_key_sets_unify(monkeypatch):
    """真正统一由各入口实际判据证明；重新登记已收敛缺口必须红。"""
    assert not rules._G40_KEY_SET_GAP
    assert not rules.g40_sanction_problems(REPO_ROOT)
    assert "state" in rules._g40_business_keys()
    assert "state" not in rules._g40_model_truth_roots()[0]
    # Restore the *old narrow set* in a mutation: it must no longer affect
    # keyword/default selection, while the existing Boolean tier stays intact.
    bool_roots = rules._g40_model_truth_roots()[1]
    monkeypatch.setattr(rules, "_g40_model_truth_roots", lambda: (frozenset(), bool_roots))
    source = ("def f(state='posted'):\n"
              "    return create(state='posted', value=data.get('state', 'posted'))\n")
    hits = _scan_rule("G-40", "backend/services/demo.py", source)
    assert {v.reason for v in hits} == {"business_literal_default_parameter",
        "business_literal_keyword_argument", "dict_default_business_value"}
    monkeypatch.setattr(rules, "_G40_KEY_SET_GAP", (_historic_g40_key_gap(),))
    problems = rules.g40_sanction_problems(REPO_ROOT, today=date(2026, 12, 30))
    assert len(problems) == 1 and "键集口径已统一" in problems[0], problems


def test_g40_key_set_gap_still_reports_expiry_and_true_convergence(monkeypatch):
    """保留原历史2026-12-31到期与收敛失效反证，不延续真实许可。"""
    assert not rules._G40_KEY_SET_GAP
    entry = _historic_g40_key_gap()
    monkeypatch.setattr(rules, "_G40_KEY_SET_GAP", (entry,))
    expiry = date.fromisoformat(entry.expires)
    before = rules.g40_sanction_problems(REPO_ROOT, today=expiry - timedelta(days=1))
    assert len(before) == 1 and "键集口径已统一" in before[0], before
    after = rules.g40_sanction_problems(REPO_ROOT, today=expiry + timedelta(days=1))
    assert any("键集口径差异" in problem and "到期" in problem for problem in after)
    assert any("键集口径已统一" in problem for problem in after)


_G40_REAL_QUERY_IMPORTS = "from sqlalchemy.orm import Session\nfrom models_finance import AccountMove\n"


@pytest.mark.parametrize("source", [
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    return db.query(AccountMove).filter_by(state='posted').all()\n",
    "from sqlalchemy.orm import Session as DBSession\nfrom models_finance import AccountMove as Voucher\n"
    "def f(db: DBSession):\n    return db.query(Voucher.id).filter_by(state='posted').first()\n",
    "import database\nimport models\n"
    "def f():\n    with database.SessionLocal() as db:\n        return db.query(models.AccountMove.id).filter_by(state='posted').first()\n",
    "from database import SecureSession\nfrom models import Invoice\n"
    "def f(db: SecureSession):\n    return db.query(Invoice.id).filter_by(direction='in').all()\n",
])
def test_g40_verified_orm_filter_is_selection_not_business_value(source):
    rel = "backend/services/demo.py"
    sites = list(rules._g40_literal_sites(ast.parse(source)))
    assert len(sites) == 1 and sites[0][-1] == "verified_orm_filter", sites
    assert not _scan_rule("G-40", rel, source)


@pytest.mark.parametrize("source", [
    # Ordinary constructor and actual write defaults are never query filters.
    _G40_REAL_QUERY_IMPORTS + "def f():\n    return AccountMove(state='posted')\n",
    "def f(state='posted', /):\n    return state\n",
    "def f(*, status='draft'):\n    return status\n",
    "def f(fake):\n    return fake.filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db):\n    return db.query(AccountMove).filter_by(state='posted')\n",
    "from fake import Session\nfrom models_finance import AccountMove\n"
    "def f(db: Session):\n    return db.query(AccountMove).filter_by(state='posted')\n",
    "from sqlalchemy.orm import Session\nfrom fake import AccountMove\n"
    "def f(db: Session):\n    return db.query(AccountMove).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    return db.query(AccountMove).filter_by(direction='in')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    return db.query(AccountMove.fake_column).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "from models import Invoice\n"
    "def f(db: Session):\n    return db.query(AccountMove, Invoice).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session = Fake()):\n    return db.query(AccountMove).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    db = Fake()\n    return db.query(AccountMove).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    AccountMove = Fake\n    return db.query(AccountMove).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    db.query = fake_query\n    return db.query(AccountMove).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    setattr(db, 'query', fake_query)\n    return db.query(AccountMove).filter_by(state='posted')\n",
    "from fake import Session\nfrom models_finance import AccountMove\n"
    "def f(db: Session):\n    from sqlalchemy.orm import Session\n    return db.query(AccountMove).filter_by(state='posted')\n",
    "import fake as models\nfrom sqlalchemy.orm import Session\n"
    "def f(db: Session):\n    return db.query(models.AccountMove).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    return db.query(AccountMove).filter_by(state='posted', **unknown)\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    alias = db\n    alias.query = fake_query\n    return db.query(AccountMove).filter_by(state='posted')\n",
    _G40_REAL_QUERY_IMPORTS + "def f(db: Session):\n    def poison():\n        nonlocal db\n        db = Fake()\n    poison()\n    return db.query(AccountMove).filter_by(state='posted')\n",
    "from sqlalchemy.orm import Session\nfrom fake import AccountMove\n"
    "class C:\n    from models_finance import AccountMove\n    def f(self, db: Session):\n        return db.query(AccountMove).filter_by(state='posted')\n",
])
def test_g40_forged_or_unproved_query_and_real_defaults_still_reject(source):
    rel = "backend/services/demo.py"
    hits = _scan_rule("G-40", rel, source)
    assert len(hits) == 1, [v.render() for v in hits]
    assert hits[0].reason in {"business_literal_keyword_argument", "business_literal_default_parameter"}
    assert all(site[-1] != "verified_orm_filter" for site in rules._g40_literal_sites(ast.parse(source)))


def test_g40_orm_query_cannot_hide_nested_business_default():
    source = _G40_REAL_QUERY_IMPORTS + (
        "def f(db: Session):\n    return db.query(AccountMove).filter_by(state=data.get('state', 'posted'))\n")
    hits = _scan_rule("G-40", "backend/services/demo.py", source)
    assert len(hits) == 1 and hits[0].reason == "dict_default_business_value"


def test_g40_query_model_columns_match_actual_sqlalchemy_mappers():
    """Actual mapped identities/columns, not a same-name fake or a hand list."""
    from sqlalchemy import inspect
    from sqlalchemy.orm import Session
    from models_finance import AccountMove
    from lineage import mapped_columns
    from tests.guard.g40_query_roles import model_columns
    exports, columns = model_columns(REPO_ROOT / "backend")
    assert exports["models.AccountMove"] == "models_finance.AccountMove"
    runtime = mapped_columns()
    assert {canonical.rpartition(".")[2] for canonical in columns} == set(runtime)
    assert rules._g40_business_keys() == frozenset({"account_code"} | {
        rules._G40_TRUTH_SUFFIX.sub("", name) for actual in runtime.values() for name in actual})
    for canonical, names in columns.items():
        module, _, model = canonical.rpartition(".")
        actual = getattr(importlib.import_module(module), model)
        mapper = inspect(actual)
        assert mapper.class_ is actual
        assert names == frozenset(attr.key for attr in mapper.column_attrs), canonical
    with Session() as session:
        query = session.query(AccountMove.id).filter_by(state="posted")
        compiled = query.statement.compile()
        assert "WHERE account_moves.state" in str(compiled)
        assert list(compiled.params.values()) == ["posted"]
        assert query.column_descriptions[0]["entity"] is AccountMove


def test_g40_audit_query_roles_match_guard():
    """Audit can show both candidates, but only the unproved one fails G-40."""
    spec = importlib.util.spec_from_file_location("audit_bvd_query_role",
        REPO_ROOT / "scripts" / "audit_business_value_defaults.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rel = "backend/services/demo.py"
    source = _G40_REAL_QUERY_IMPORTS + (
        "def proved(db: Session):\n    return db.query(AccountMove).filter_by(state='posted')\n"
        "def unproved(db):\n    return db.query(AccountMove).filter_by(state='posted')\n")
    sites = module.sites_from_source(rel, source)
    assert [row['role'] for row in sites] == ["verified_orm_filter", "unproved_session_receiver"]
    hits = _scan_rule("G-40", rel, source)
    assert [(v.line, v.reason) for v in hits] == [(sites[1]['line'], "business_literal_keyword_argument")]


def test_g40_violations_discriminate_the_triggered_branch():
    """多分支判据的每条 yield 必须自报命中分支（#193：一条文案担两种语义会报出假提示）。

    两件事一起钉死：判据里新增分支却不写 reason 直接红；reason 写了但没有任何
    样例打到（死分支，等于没测）也直接红。
    """
    tree = ast.parse((REPO_ROOT / "tests" / "guard" / "rules.py").read_text(encoding="utf-8"))
    detector = next(f for f in ast.walk(tree)
                    if isinstance(f, ast.FunctionDef) and f.name == "_detect_g40")
    declared: list[str] = []
    for call in ast.walk(detector):
        if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "Violation":
            reason = next((kw.value.value for kw in call.keywords if kw.arg == "reason"), None)
            assert reason, (
                f"G-40 第 {call.lineno} 行的报错没写 reason：用户与 AI 都无法判断是哪条分支命中"
            )
            declared.append(reason)
    assert len(declared) == len(set(declared)), f"G-40 分支标识重复：{declared}"

    fired: set[str] = set()
    for rel, source in SAMPLES["G-40"][0]:
        for violation in _scan_rule("G-40", rel, source):
            if violation.rule == "G-40":
                fired.add(violation.reason)
    dead = sorted(set(declared) - fired)
    assert not dead, f"G-40 以下分支没有任何坏样例打到（判据写了但没测）：{dead}"


def test_violation_render_contains_rule_id_and_location():
    bad = SAMPLES["G-02"][0][0]
    (violation,) = _scan_rule("G-02", *bad)
    assert violation.render() == f"[G-02] {bad[0]}:4 tests 内禁止 time.sleep，改用 fixture/mock 控制时间"


def test_real_directory_error_rules_have_no_unexcused_violations():
    found = rules.scan_repo(REPO_ROOT)
    kept, stale = apply_allowlist(found, CLEANUP_ENTRIES)
    # 显式确认合法的形态（REVIEW_ACKNOWLEDGED，#121）先分流——仅 review 级可确认。
    unack, _acked, stale_acked = acknowledged(kept)
    # error 级：一律阻塞（原有语义不变）。
    error_kept = [v for v in unack if rules.RULE_META[v.rule].severity == "error"]
    assert not error_kept, "真实目录存在未豁免违规：\n" + "\n".join(v.render() for v in error_kept)
    # review 级（#120 G-30）：同样须显式确认。
    review_unack = [v for v in unack if rules.RULE_META[v.rule].severity == "review"]
    assert not review_unack, (
        "存在未确认的 review 级违规（合法形态请登记 allowlist.REVIEW_ACKNOWLEDGED）：\n"
        + "\n".join(v.render() for v in review_unack)
    )
    assert not stale, "存在过期豁免条目（违规已消失，请删除）：\n" + "\n".join(
        f"{entry.rule} {entry.path}" for entry in stale
    )
    assert not stale_acked, "存在过期确认条目（违规已消失，请删除）：\n" + "\n".join(
        f"{rule} {path}" for rule, path in stale_acked
    )


def test_error_violation_cannot_be_acknowledged(monkeypatch):
    """error 级违规不得被 REVIEW_ACKNOWLEDGED 静默（#160）。"""
    violation = rules.Violation("G-03", "tests/fixtures/locked.py", 1, "条件分支内断言")
    monkeypatch.setattr(
        allowlist, "REVIEW_ACKNOWLEDGED",
        frozenset({("G-03", "tests/fixtures/locked.py")}),
    )
    unack, acked, stale = allowlist.acknowledged([violation])
    assert unack == [violation]
    assert acked == []
    assert stale == []


def test_review_violation_can_still_be_acknowledged(monkeypatch):
    """review 级规则仍可走显式确认（#160 不放宽 review 通道）。"""
    violation = rules.Violation("G-30", "tests/unit/test_demo.py", 1, "同名模块级测试")
    monkeypatch.setattr(
        allowlist, "REVIEW_ACKNOWLEDGED",
        frozenset({("G-30", "tests/unit/test_demo.py")}),
    )
    unack, acked, stale = allowlist.acknowledged([violation])
    assert unack == []
    assert acked == [violation]
    assert stale == []


def test_acknowledged_entry_without_violation_is_stale(monkeypatch):
    """登记了却零命中必须报红；部分扫描看不到的路径不得误判（#160）。"""
    monkeypatch.setattr(
        allowlist, "REVIEW_ACKNOWLEDGED",
        frozenset({("G-30", "tests/unit/test_demo.py")}),
    )
    unack, acked, stale = allowlist.acknowledged([])
    assert unack == [] and acked == []
    assert stale == [("G-30", "tests/unit/test_demo.py")]
    _, _, scoped = allowlist.acknowledged([], stale_scope={"tests/other.py"})
    assert scoped == []


def test_new_violation_beyond_allowlist_stays_red():
    entry = CleanupEntry(rule="G-02", path="tests/unit/test_demo.py", ticket="#99", reason="演练", max_count=1)
    violations = [
        rules.Violation("G-02", "tests/unit/test_demo.py", 3, "存量"),
        rules.Violation("G-02", "tests/unit/test_demo.py", 9, "新增"),
    ]
    kept, stale = apply_allowlist(violations, (entry,))
    assert len(kept) == 1 and kept[0].line == 9, "超出 max_count 的新增违规必须保持红色"
    assert not stale


def test_allowlist_match_requires_same_path():
    entry = CleanupEntry(rule="G-02", path="tests/unit/test_demo.py", ticket="#99", reason="演练")
    kept, _ = apply_allowlist([rules.Violation("G-02", "tests/integration/other.py", 3, "新增")], (entry,))
    assert len(kept) == 1, "其他路径的违规不得被豁免"


def test_stale_allowlist_entry_is_reported():
    entry = CleanupEntry(rule="G-02", path="tests/unit/test_demo.py", ticket="#99", reason="演练")
    _, stale = apply_allowlist([], (entry,))
    assert stale == [entry], "违规已消失却保留条目必须报红"


def test_stale_judgment_limited_to_scan_scope():
    """staged 部分扫描看不到范围外的文件，范围外条目零命中不得判过期。"""
    entry = CleanupEntry(rule="G-01", path="tests/e2e/legacy_demo.py", ticket="#58", reason="存量豁免")
    violation = rules.Violation("G-02", "tests/unit/test_demo.py", 3, "新增")

    kept, stale = apply_allowlist([violation], (entry,), stale_scope={"tests/unit/test_demo.py"})
    assert kept == [violation]
    assert stale == [], "不在本次扫描范围的条目不能判过期"

    _, stale = apply_allowlist([], (entry,), stale_scope={"tests/e2e/legacy_demo.py"})
    assert stale == [entry], "扫描覆盖登记路径且零命中时仍要报过期"


def test_cleanup_entry_requires_ticket_and_reason():
    """清理期豁免即使当前为空，条目校验也必须保持有效。"""
    for kwargs in (
        {"ticket": "57"},
        {"reason": "  "},
        {"max_count": 0},
    ):
        values = {
            "rule": "G-08",
            "path": "frontend/tests/e2e/demo.spec.js",
            "ticket": "#57",
            "reason": "演练",
        }
        values.update(kwargs)
        with pytest.raises(ValueError):
            CleanupEntry(**values)


def test_cleanup_entry_requires_defined_rule():
    """条目引用的规则必须真实存在；写错 ID 在登记时直接报错，而不是永远匹配不上。"""
    with pytest.raises(ValueError, match="未定义的规则"):
        CleanupEntry(
            rule="G-99",
            path="frontend/tests/e2e/demo.spec.js",
            ticket="#99",
            reason="演练",
        )
    entry = CleanupEntry(
        rule="G-08", path="frontend/tests/e2e/demo.spec.js", ticket="#99", reason="演练",
    )
    assert entry.max_count == 1


def test_scopes_skip_generated_and_ignored_directories(tmp_path):
    scope = rules.FileScope(includes=(("pkg", "**/*.py"),), excludes=("pkg/gen/",))
    (tmp_path / "pkg/gen").mkdir(parents=True)
    (tmp_path / "pkg/real.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg/gen/gen.py").write_text("y = 2\n", encoding="utf-8")
    files = [rel for rel, _ in rules.iter_scope_files(tmp_path, scope)]
    assert files == ["pkg/real.py"]


def test_backend_scopes_cover_production_and_fix_exclusions(tmp_path):
    """G-10/15/16 必须覆盖生产目录；migrations/scripts/ARCHIVE/policy 的取舍显式固定。"""
    produced = (
        "backend/routers/demo.py",
        "backend/commands/demo.py",
        "backend/crud/finance/demo.py",
        "backend/reports/demo.py",
        "backend/engine_ledger.py",
        "backend/accounting_engine.py",
        "backend/cost_engine.py",
        "backend/crud/reports.py",
    )
    skipped = (
        "backend/migrations/m.py",
        "backend/scripts/gen.py",
        "backend/ARCHIVE/old.py",
        "backend/policy/facts.py",
    )
    for rel in (*produced, *skipped):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")

    def scope_files(scope_name: str) -> set[str]:
        return {rel for rel, _ in rules.iter_scope_files(tmp_path, rules.SCOPES[scope_name])}

    backend = scope_files("python_backend")
    assert set(produced[:5]) <= backend, "G-10/11/12/13 必须覆盖 routers/commands/crud/reports/engine"
    assert not backend & set(skipped[:3]), "生产规则不得扫描 migrations/scripts/ARCHIVE"

    # policy/ 只对 G-15 豁免：评估默认日不是业务记录日期。
    business = scope_files("python_business_date")
    assert "backend/routers/demo.py" in business
    assert "backend/policy/facts.py" not in business
    assert "backend/policy/facts.py" in backend

    money = scope_files("python_money")
    assert {
        "backend/crud/finance/demo.py",
        "backend/reports/demo.py",
        "backend/crud/reports.py",
        "backend/routers/demo.py",
        "backend/accounting_engine.py",
        "backend/cost_engine.py",
    } <= money
    assert "backend/scripts/demo.py" not in money, "G-16 不扫历史脚本与迁移"


def test_scope_path_matching_agrees_with_real_glob_enumeration():
    """暂存模式按路径判断范围；路径匹配器必须与工作区 glob 枚举一致。"""
    for scope_name, scope in rules.SCOPES.items():
        for rel, _ in rules.iter_scope_files(REPO_ROOT, scope):
            assert rules.scope_matches(rel, scope), f"{scope_name} 路径匹配器漏掉真实文件：{rel}"
    handler_scope = rules.SCOPES["python_handlers"]
    assert rules.scope_matches("backend/engine_ledger.py", handler_scope)
    assert not rules.scope_matches("backend/sub/engine_x.py", handler_scope), "engine_*.py 只覆盖 backend 顶层"
    test_scope = rules.SCOPES["python_tests"]
    assert rules.scope_matches("tests/a.py", test_scope), "**/*.py 必须匹配 tests 顶层文件"
    assert not rules.scope_matches("tests/fixtures/gen.py", test_scope), "排除前缀必须生效"


def test_frontend_test_scope_includes_support_helpers():
    """frontend/tests/support/ 是测试辅助代码，同样纳入 G-09/G-21 扫描。"""
    scope = rules.SCOPES["js_frontend_tests"]
    assert rules.scope_matches("frontend/tests/support/list-waits.js", scope)
    assert rules.scope_matches("frontend/tests/unit/demo.test.js", scope)
    assert not rules.scope_matches("frontend/tests/e2e/qiaoyou-real-data.spec.js", scope)
    assert rules.is_scoped_path("frontend/tests/support/list-waits.js")


def test_identity_reads_scope_covers_mcp_server_and_main_py():
    """G-36 作用域锁定（审查 M7）：mcp_server 与 backend/main.py 在扫描范围内。

    mcp_server/tools.py 曾以直读身份决定申报期频率（业务决策），backend/main.py
    有端点回显读；两者此前都不在 python_identity_reads 范围内，形成作用域盲区。
    """
    scope = rules.SCOPES["python_identity_reads"]
    for rel in ("mcp_server/tools.py", "mcp_server/prompts.py",
                "mcp_server/account_context.py", "backend/main.py"):
        assert rules.scope_matches(rel, scope), f"{rel} 必须在 G-36 扫描范围内"


def test_scan_sources_scans_provided_content_without_worktree_files():
    """暂存扫描只认调用方给的内容：即使工作区没有该文件，也能命中违规。"""
    problems = rules.scan_sources(
        [("tests/integration/test_demo.py", "def test_demo():\n    print('调试')\n    assert 1 + 1 == 2\n")]
    )
    assert [violation.rule for violation in problems] == ["G-01"]


def test_rules_have_unique_ids_and_known_severities():
    """唯一性必须查在索引前的声明元组上。

    旧断言 `len(RULE_META) == len(set(RULE_META))` 是同义反复：RULE_META 已经是
    dict，重复的 rule_id 在 dict 推导阶段就折叠成一条，任何时候两条都相等，
    抓不到「同一个 ID 注册两次、后一条静默覆盖描述」（G-03 实际发生过）。
    """
    declared = [meta.rule_id for meta in rules.RULE_META_ENTRIES]
    duplicated = sorted({rule_id for rule_id in declared if declared.count(rule_id) > 1})
    assert not duplicated, f"RULE_META 重复注册（dict 会静默保留最后一条描述）：{duplicated}"
    assert len(rules.RULE_META) == len(declared), "索引后的规则目录与声明条目不一致"
    for meta in rules.RULE_META.values():
        assert meta.severity in {"error", "cleanup", "review"}
        assert meta.description.strip()


def test_rule_meta_indexing_rejects_duplicated_rule_id():
    """重复注册在索引阶段就报错，而不是等下游用到错误描述（#120 G-03 增补的缺陷形态）。"""
    duplicated = (
        rules.RuleMeta("G-77", "合成规则：第一条描述", "error"),
        rules.RuleMeta("G-77", "合成规则：后写的描述会静默顶掉第一条", "error"),
    )
    with pytest.raises(ValueError, match="重复注册"):
        rules._index_rule_meta(duplicated)


def test_g03_meta_description_covers_all_declared_forms():
    """_detect_g03 三处 yield 都报 G-03，注册描述必须同时覆盖三种形态。

    历史上 G-03 注册了两次（assert True/空测试 + 条件分支空转），dict 推导留下后者，
    护栏报出的描述与实际判据脱节。
    """
    description = rules.RULE_META["G-03"].description
    for form in ("assert True", "空测试", "If 分支"):
        assert form in description, f"G-03 描述缺形态「{form}」：{description}"


def test_python_detector_crash_is_raised_with_rule_and_path(monkeypatch):
    """检测器崩溃必须带规则 ID 与文件定位上抛，绝不吞成「0 违规」（G-40 红线不许兜底）。

    生成器检测器在 yield 中途崩溃同样要被抓到——扫描器显式消费完整生成器。
    """
    def _crash_midway(rel, tree):
        yield rules.Violation("G-01", rel, 1, "合成违规")
        raise AttributeError("'Name' object has no attribute 'value'")

    monkeypatch.setitem(rules.PYTHON_DETECTORS, "G-01", _crash_midway)
    with pytest.raises(rules.GuardDetectorError) as excinfo:
        rules.scan_python_source("backend/crud/finance/demo.py", "x = 1\n", ["G-01"])
    message = str(excinfo.value)
    assert "G-01" in message, f"崩溃信息缺规则 ID：{message}"
    assert "backend/crud/finance/demo.py" in message, f"崩溃信息缺文件路径：{message}"
    assert isinstance(excinfo.value.__cause__, AttributeError), "原始异常必须保留在 __cause__"


def test_bare_quantize_call_does_not_crash_g29_detector():
    """裸名 quantize(...) 曾让 G-29 检测器崩栈（护栏自身缺陷，全部门禁一起挂）。

    修复只保证不崩，语义不变：这种写法不是乘除结果，仍然不在命中范围。
    """
    problems = rules.scan_python_source(
        "backend/crud/finance/demo.py", "def f(y, q):\n    return quantize(y)\n", ["G-29"]
    )
    assert problems == [], f"裸 quantize(...) 不该命中 G-29：{[v.render() for v in problems]}"
    hit = rules.scan_python_source(
        "backend/crud/finance/demo.py", "def f(y, q):\n    return (q * 2).quantize(y)\n", ["G-29"]
    )
    assert [v.rule for v in hit] == ["G-29"], "乘除结果 quantize 无 rounding 必须仍报红"
