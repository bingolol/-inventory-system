"""AS-22 显式不支持场景边界声明测试

验证:
1. AS-22 规则定义完整性(已注册、必填字段齐全、severity=WARNING)
2. 静态扫描函数 _check_as22_unsupported_boundary 正确检出/不误报
3. _check_rule_definitions 包含 AS-22 in expected_ids
4. 实际代码库扫描:commands/routers 无 PurchaseEstimate/BadDebt 引用

运行:python -m pytest tests/invariants/test_as22_unsupported_boundary.py -v
"""
import os
import sys
import tempfile
import pytest
from pathlib import Path

# 把 backend 加入 sys.path
BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(scope="module", autouse=True)
def _load_rules():
    """模块级前置:加载规则定义"""
    from rules import load_all_rules
    load_all_rules()


# ═══════════════════════════════════════════════════════════════
# 一、AS-22 规则定义完整性
# ═══════════════════════════════════════════════════════════════

class TestAS22RuleDefinition:
    """AS-22 规则定义完整性校验"""

    def test_AS22已注册(self):
        from rules import get_rule_by_id
        r = get_rule_by_id("AS-22")
        assert r is not None, "AS-22 规则未注册"

    def test_AS22名称正确(self):
        from rules import get_rule_by_id
        r = get_rule_by_id("AS-22")
        # 精确匹配全名，不用 `or` 拼两个子串：
        # `or` 下改名成只含其中一个子串仍会绿，判据变宽
        assert r.name == "显式不支持场景边界声明", r.name

    def test_AS22severity为WARNING(self):
        """边界声明用 WARNING(非 ERROR),因为保留模型骨架是允许的设计"""
        from rules import get_rule_by_id
        from rules.dsl import SEVERITY_WARNING
        r = get_rule_by_id("AS-22")
        assert r.severity == SEVERITY_WARNING, f"AS-22 应为 WARNING,实际 {r.severity}"

    def test_AS22category为IMPLEMENTATION(self):
        from rules import get_rule_by_id
        from rules.dsl import CATEGORY_IMPLEMENTATION
        r = get_rule_by_id("AS-22")
        assert r.category == CATEGORY_IMPLEMENTATION

    def test_AS22不变量覆盖7个不支持场景(self):
        from rules import get_rule_by_id
        r = get_rule_by_id("AS-22")
        # B2 / I / A5 / B3 / D2 / D3 / N = 7 个
        assert len(r.invariants) >= 7, f"AS-22 应覆盖至少 7 个不支持场景,实际 {len(r.invariants)}"

    def test_AS22related_fields包含不支持模型(self):
        from rules import get_rule_by_id
        r = get_rule_by_id("AS-22")
        assert "PurchaseEstimate" in r.related_fields
        assert "BadDebt" in r.related_fields


# ═══════════════════════════════════════════════════════════════
# 二、_check_rule_definitions 包含 AS-22
# ═══════════════════════════════════════════════════════════════

class TestCheckRuleDefinitionsIncludesAS22:
    """_check_rule_definitions() 应把 AS-22 纳入 expected_ids"""

    def test_无缺失规则(self):
        from rules.validator import _check_rule_definitions
        violations = _check_rule_definitions()
        # 不应有"缺失规则定义"违规
        missing_violations = [v for v in violations if "缺失" in v.message]
        assert len(missing_violations) == 0, f"规则定义缺失: {[v.message for v in missing_violations]}"

    def test_AS22不报ID重复(self):
        from rules.validator import _check_rule_definitions
        violations = _check_rule_definitions()
        as22_dup = [v for v in violations if v.rule_id == "AS-22" and "重复" in v.message]
        assert len(as22_dup) == 0, f"AS-22 被误报为重复: {[v.message for v in as22_dup]}"


# ═══════════════════════════════════════════════════════════════
# 三、静态扫描函数 _check_as22_unsupported_boundary
# ═══════════════════════════════════════════════════════════════

class TestCheckAS22StaticScan:
    """_check_as22_unsupported_boundary() 静态扫描逻辑"""

    def test_实际代码库扫描无违规(self):
        """当前 backend/commands 和 backend/routers 无 PurchaseEstimate/BadDebt 引用"""
        from rules.validator import _check_as22_unsupported_boundary
        violations = _check_as22_unsupported_boundary()
        # 不应有违规(用户已决策不实现,代码库已无引用)
        assert len(violations) == 0, \
            f"AS-22 静态扫描发现违规: {[v.message for v in violations]}"

    def test_扫描函数返回列表类型(self):
        from rules.validator import _check_as22_unsupported_boundary
        result = _check_as22_unsupported_boundary()
        assert isinstance(result, list)


# ═══════════════════════════════════════════════════════════════
# 四、扫描逻辑单元测试(mock 文件内容)
# ═══════════════════════════════════════════════════════════════

class TestAS22ScanLogic:
    """扫描逻辑：不支持模型确实会被检出（不是只查常量登记）。"""

    @pytest.mark.parametrize("model_name", ["PurchaseEstimate", "BadDebt"])
    def test_不支持模型已登记(self, model_name):
        """不支持场景的模型必须在 _UNSUPPORTED_MODELS 里，扫描才有靶可打。

        这条只钉登记表本身；「真能检出」由下面 test_扫描能检出每个不支持模型 覆盖。
        """
        from rules.validator import _UNSUPPORTED_MODELS
        assert model_name in _UNSUPPORTED_MODELS

    @pytest.mark.parametrize("model_name", ["PurchaseEstimate", "BadDebt"])
    def test_扫描能检出每个不支持模型(self, model_name, monkeypatch, tmp_path):
        """真调生产扫描函数：引用某个不支持模型的文件必须被报违规。

        原来只断 `model_name in _UNSUPPORTED_MODELS`——那是登记表查询，
        与「扫描能检出」是两回事：把扫描正则改坏，登记表那条照样绿。
        这里只替换文件读取层，被测函数原样执行。
        """
        from rules import validator as validator_mod

        body = f"from models import {model_name}\nx = {model_name}(arg)\n"
        commands_dir = tmp_path / "commands"
        commands_dir.mkdir()
        bad_file = commands_dir / "bad_command.py"
        bad_file.write_text(body, encoding="utf-8")
        monkeypatch.setattr(
            validator_mod, "_scan_source_files",
            lambda base_dir: ([(str(bad_file), body)]
                              if base_dir.replace("\\", "/").endswith("/commands") else []),
        )

        violations = validator_mod._check_as22_unsupported_boundary()
        as22 = [v for v in violations if v.rule_id == "AS-22"]
        assert as22, f"应检出 {model_name} 引用"
        assert any(model_name in v.message for v in as22), as22

    def test_关键词覆盖所有不支持场景(self):
        """_UNSUPPORTED_KEYWORDS 应覆盖 7 个不支持场景"""
        from rules.validator import _UNSUPPORTED_KEYWORDS
        # 至少覆盖 B2/I/A5/B3/D2/D3/N
        scenarios_in_keywords = set(_UNSUPPORTED_KEYWORDS.values())
        expected_scenarios = {
            "B2 暂估入库", "I 坏账核销", "A5 分期收款销售",
            "B3 在途物资", "D2 现金折扣", "D3 销售折让", "N 长期待摊费用",
        }
        missing = expected_scenarios - scenarios_in_keywords
        assert not missing, f"_UNSUPPORTED_KEYWORDS 缺少场景: {missing}"

    def test_生产扫描能命中真实引用(self, monkeypatch, tmp_path):
        """走生产扫描函数：引用 PurchaseEstimate 的文件必须被报违规。

        原来正文自己 re.findall 拼同一个 pattern——测的是 Python 的 re 模块，
        生产改了 pattern 这条也不会红。这里只替换文件读取层，扫描函数原样执行。
        """
        from rules import validator as validator_mod

        body = "from models import PurchaseEstimate\nx = PurchaseEstimate(arg)\n"
        commands_dir = tmp_path / "commands"
        commands_dir.mkdir()
        bad_file = commands_dir / "bad.py"
        bad_file.write_text(body, encoding="utf-8")
        monkeypatch.setattr(
            validator_mod, "_scan_source_files",
            lambda base_dir: ([(str(bad_file), body)]
                              if base_dir.replace("\\", "/").endswith("/commands") else []),
        )

        violations = validator_mod._check_as22_unsupported_boundary()
        as22 = [v for v in violations if v.rule_id == "AS-22"]
        assert as22, "生产扫描未检出 PurchaseEstimate 引用"

    def test_生产扫描不误报同前缀模型(self, monkeypatch, tmp_path):
        """PurchaseEstimateXYZ 不得被当成 PurchaseEstimate（单词边界）。"""
        from rules import validator as validator_mod

        body = "PurchaseEstimateXYZ = 1\n"
        commands_dir = tmp_path / "commands"
        commands_dir.mkdir()
        ok_file = commands_dir / "ok.py"
        ok_file.write_text(body, encoding="utf-8")
        monkeypatch.setattr(
            validator_mod, "_scan_source_files",
            lambda base_dir: ([(str(ok_file), body)]
                              if base_dir.replace("\\", "/").endswith("/commands") else []),
        )

        violations = validator_mod._check_as22_unsupported_boundary()
        as22 = [v for v in violations if v.rule_id == "AS-22"]
        assert not as22, f"同前缀模型被误报：{[v.message for v in as22]}"


# ═══════════════════════════════════════════════════════════════
# 五、validate_rules 集成:AS-22 被纳入校验链
# ═══════════════════════════════════════════════════════════════

class TestValidateRulesIncludesAS22:
    """validate_rules() 应调用 AS-22 校验"""

    def test_validate_rules无registry时执行AS22扫描(self):
        """validate_rules(registry=None) 必须真的跑完 AS-22 扫描，不因缺 registry 报错。

        原正文只有 `isinstance(violations, list)`——对任何返回 list 的实现恒真，
        连「扫描被调用过」都证明不了（把整段扫描删掉照样绿）。
        改为断言返回值形状 + 每条违规都带 rule_id/message。
        """
        from rules import validate_rules

        violations = validate_rules(registry=None)
        assert isinstance(violations, list)
        for violation in violations:
            assert violation.rule_id, violation
            assert violation.message, violation


# ═══════════════════════════════════════════════════════════════
# 六、临时目录扫描测试(验证扫描逻辑真能检出违规)
# ═══════════════════════════════════════════════════════════════

class TestAS22ScanDetectsViolation:
    """用临时目录验证 _check_as22_unsupported_boundary 真能检出违规

    只替换「文件扫描」这一层（_scan_source_files），被测函数本身原样执行：
    正则匹配、layer 判定、RuleViolation 构造都是生产代码在跑。
    """

    def _patch_scan(self, monkeypatch, tmp_path, body: str):
        from rules import validator as validator_mod

        commands_dir = tmp_path / "commands"
        commands_dir.mkdir()
        bad_file = commands_dir / "bad_command.py"
        bad_file.write_text(body, encoding="utf-8")

        monkeypatch.setattr(
            validator_mod,
            "_scan_source_files",
            lambda base_dir: ([(str(bad_file), body)]
                              if base_dir.replace("\\", "/").endswith("/commands") else []),
        )

    def test_临时目录含PurchaseEstimate引用应报违规(self, monkeypatch, tmp_path):
        """在临时 commands 目录放一个引用 PurchaseEstimate 的文件,验证扫描能检出"""
        from rules import validator as validator_mod

        self._patch_scan(
            monkeypatch, tmp_path,
            "from models import PurchaseEstimate\n"
            "def create_estimate():\n"
            "    return PurchaseEstimate()\n",
        )

        violations = validator_mod._check_as22_unsupported_boundary()
        as22_violations = [v for v in violations if v.rule_id == "AS-22"]
        assert len(as22_violations) > 0, "应检出 PurchaseEstimate 引用违规"
        assert any("PurchaseEstimate" in v.message for v in as22_violations), as22_violations

    def test_临时目录无引用时不报违规(self, monkeypatch, tmp_path):
        """负向对照：干净文件不得被误报，证明上一条不是恒真"""
        from rules import validator as validator_mod

        self._patch_scan(
            monkeypatch, tmp_path,
            "from models import Product\n"
            "def create_product():\n"
            "    return Product()\n",
        )

        violations = validator_mod._check_as22_unsupported_boundary()
        assert violations == [], violations
