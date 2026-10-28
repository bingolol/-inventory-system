"""护栏自测（#47）：每条规则坏/好合成样例 + 真实目录扫描 + 白名单行为。

坏样例注入后必须报红，好样例必须全绿；真实目录上 error 规则 0 未豁免违规。
"""
from __future__ import annotations

from pathlib import Path

from tests.guard import rules
from tests.guard.allowlist import CLEANUP_ALLOWLIST, CleanupEntry, apply_allowlist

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
        ],
        [
            ("tests/unit/test_demo.py", "def test_demo():\n    assert 1 + 1 == 2\n"),
            # 显式跳过的用例不要求断言，避免把 skip 误判为空测试。
            ("tests/unit/test_demo.py", 'import pytest\n\n@pytest.mark.skip(reason="等 #50")\ndef test_demo():\n    """待实现"""\n'),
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
        ],
        [
            # console 捕获器白名单，不触发 G-21。
            ("frontend/tests/e2e/consoleErrors.spec.js", "console.error('diagnostic');\n"),
            ("frontend/tests/e2e/accountingGuide.spec.js", "console.warn('diagnostic');\n"),
        ],
    ),
}


def _scan_rule(rule_id: str, rel: str, source: str) -> list[rules.Violation]:
    if rel.endswith(".py"):
        return rules.scan_python_source(rel, source, [rule_id])
    return rules.scan_javascript_source(rel, source, [rule_id])


def test_every_landed_rule_has_bad_and_good_samples():
    landed = set(rules.PYTHON_DETECTORS) | set(rules.JS_DETECTORS)
    assert landed == set(SAMPLES), f"样例与已落地规则不一致：缺 {landed - set(SAMPLES)}，多 {set(SAMPLES) - landed}"
    for rule_id, (bad, good) in SAMPLES.items():
        assert bad, f"{rule_id} 缺坏样例"
        assert good, f"{rule_id} 缺好样例"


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


def test_violation_render_contains_rule_id_and_location():
    bad = SAMPLES["G-02"][0][0]
    (violation,) = _scan_rule("G-02", *bad)
    assert violation.render() == f"[G-02] {bad[0]}:4 tests 内禁止 time.sleep，改用 fixture/mock 控制时间"


def test_real_directory_error_rules_have_no_unexcused_violations():
    found = rules.scan_repo(REPO_ROOT)
    kept, stale = apply_allowlist(found)
    assert not kept, "真实目录存在未豁免违规：\n" + "\n".join(v.render() for v in kept)
    assert not stale, "白名单条目已过期（违规已消失，请删除条目）：\n" + "\n".join(
        f"{e.rule} {e.path}（{e.ticket}）" for e in stale
    )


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


def test_allowlist_entries_are_valid_and_reference_landed_rules():
    for entry in CLEANUP_ALLOWLIST:
        assert entry.rule in rules.ALL_RULE_IDS, f"条目引用了未落地规则：{entry.rule}"
        assert entry.ticket.startswith("#"), "条目必须带票号"
        assert entry.reason.strip(), "条目必须带原因"


def test_real_allowlist_covers_current_known_debt():
    found = rules.scan_repo(REPO_ROOT)
    by_key = {(v.rule, v.path) for v in found}
    for entry in CLEANUP_ALLOWLIST:
        assert (entry.rule, entry.path) in by_key, (
            f"白名单条目没有对应违规（可能已修复，请删条目或核对路径）：{entry.rule} {entry.path}"
        )


def test_scopes_skip_generated_and_ignored_directories(tmp_path):
    scope = rules.FileScope(includes=(("pkg", "**/*.py"),), excludes=("pkg/gen/",))
    (tmp_path / "pkg/gen").mkdir(parents=True)
    (tmp_path / "pkg/real.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg/gen/gen.py").write_text("y = 2\n", encoding="utf-8")
    files = [rel for rel, _ in rules.iter_scope_files(tmp_path, scope)]
    assert files == ["pkg/real.py"]


def test_rules_have_unique_ids_and_known_severities():
    assert len(rules.RULE_META) == len(set(rules.RULE_META)), "规则 ID 重复"
    for meta in rules.RULE_META.values():
        assert meta.severity in {"error", "cleanup", "review"}
        assert meta.description.strip()
