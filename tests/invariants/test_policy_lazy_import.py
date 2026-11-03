"""政策包的导入顺序锁（#206）

`policy/__init__.py` 急切 re-export `entity_profile` 时，models.py 第 8 行
`from policy.defaults import ...` 会先执行包初始化，那一刻一个模型类都还没定义，
entity_profile 的顶层 `from models import Account` 就取不到 Account——它的血缘声明
也就没法写成列引用。

改成 PEP 562 惰性导出后这个顺序不再成立，但当时没有任何用例测过导入顺序：
改回急切导入也不会有测试红，所以补了这组用例。这里钉住三件事——`import models`
不再拖起 entity_profile、它的列引用声明在模型图之外当场注册、包级入口照常可用。

运行：pytest tests/invariants/test_policy_lazy_import.py -v
"""
import os
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"


def _run(code: str) -> subprocess.CompletedProcess:
    """在干净解释器里跑一段导入代码：同进程里 models 早就导入过了，测不出顺序。

    工作区环境变量整体继承 conftest 建立的那个：另指一个目录会缺所有权标记，
    `workspace._validate_test_workspace` 会在导入 database 时就拒绝加载。
    """
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, (
        f"导入失败（rc={result.returncode}）：\n{result.stderr[-1500:]}")


def test_import_models_单独导入不再报_partially_initialized():
    """回归本票开工前的现场：那一刻 Account 还不存在，列引用声明直接 ImportError"""
    result = _run("import models")
    _ok(result)
    assert "partially initialized" not in result.stderr, result.stderr[-800:]


def test_models_的导入链不再拉起_entity_profile():
    """包初始化不再急切导 entity_profile——这是它能用列引用声明的前提"""
    result = _run(
        "import sys\n"
        "import models\n"
        "print('loaded' if 'policy.entity_profile' in sys.modules else 'clean')")
    _ok(result)
    assert result.stdout.strip().endswith("clean"), (
        "entity_profile 又在 models 的导入链里被执行了，"
        "它那一刻还取不到 Account，列引用声明会在 import 期就炸")


def test_entity_profile_的列引用声明在模型图外当场注册():
    """声明在装饰器求值时当场入表：层级取后缀、来源取列元数据

    列引用写法的首参必须来自已建好的映射类，「在模型图里求值、只能延后补做」这种情况
    已经不存在（registry 的延后校验通道随字符串写法一起删除），所以这里只断言注册结果。
    """
    result = _run(
        "import models\n"
        "from lineage import REGISTRY\n"
        "import policy.entity_profile\n"
        "hits = [(r.tier, r.source) for r in REGISTRY.reads\n"
        "        if r.field.path == 'Account.taxpayer_type_l3']\n"
        "print(hits)")
    _ok(result)
    assert result.stdout.strip() == "[('L3', 'policy')]", (
        f"声明应带 L3/policy 当场入表，实际：{result.stdout.strip()}")


def test_entity_profile_作为第一条导入也能成():
    """反序入口：先碰 policy.entity_profile，它再触发 models 导入也要成立"""
    result = _run(
        "from policy.entity_profile import build_profile\n"
        "import models\n"
        "print('ok')")
    _ok(result)
    assert "partially initialized" not in result.stderr, result.stderr[-800:]


def test_policy_包级入口仍然可用():
    """惰性导出不能改坏现有取数：包级名字、子模块回退、`from policy import X` 三条路"""
    result = _run(
        "import policy\n"
        "from policy import PolicyEngine, build_profile, VAT_LEGAL_RATES, "
        "map_vat_to_main_form, EntityProfile, business_date\n"
        "missing = [n for n in policy.__all__ if not hasattr(policy, n)]\n"
        "print(len(policy.__all__), missing)")
    _ok(result)
    count, missing = result.stdout.split()
    assert missing == "[]", f"包级名字解析不出：{missing}"
    assert int(count) >= 40, f"导出面比改惰性导出前收窄了：{count} 个名字"
