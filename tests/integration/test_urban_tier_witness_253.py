"""#253：城建税档次迁移的人证关口口径（纯函数层，不启动整脚本）。

脚本本体要加载真实工作区（`INVENTORY_TEST_MODE` + 标记文件），测试里起不来；
所以把关口的**判定口径**抽成纯函数 `unconfirmed_accounts` 单独钉住。

口径：每一个待回填账本都要显式 `--confirm-row`，缺一个就拒写；
不接受整表一键确认（那等于没有关口）。
"""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'migrate_urban_tax_tier.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('urban_tier_script', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Test人证关口口径:
    def test_一个都没确认时全部待确认(self):
        module = _load_module()
        assert module.unconfirmed_accounts([1, 2], []) == [1, 2]

    def test_只确认部分时列出缺的那些(self):
        module = _load_module()
        assert module.unconfirmed_accounts([1, 2, 3], [1, 3]) == [2]

    def test_全部确认时没有缺口(self):
        module = _load_module()
        assert module.unconfirmed_accounts([1, 2], [1, 2]) == []

    def test_确认了计划外的id不算数(self):
        module = _load_module()
        assert module.unconfirmed_accounts([1, 2], [1, 2, 99]) == []
        # 99 不在计划内，但计划内的两行都确认了 → 放行

    def test_没有待改行时也不需要确认(self):
        module = _load_module()
        assert module.unconfirmed_accounts([], []) == []