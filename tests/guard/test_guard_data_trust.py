"""数据可信度冻结清单自测（#244）：真实仓库棘轮 + 每条规则坏/好样例 + 棘轮四条规则单测。

quick 层入口：真实目录上冻结清单 0 红灯（存量全部在册、新增违规立刻红、
基线文件结构非法立刻红）。条目匹配按 (rule, file) 条数对齐（行号漂移免疫）。
"""
from __future__ import annotations

import ast
import json
import warnings
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.guard import rules, rules_data_trust as rdt

REPO_ROOT = Path(__file__).resolve().parents[2]

TOMORROW = (date.today() + timedelta(days=30)).isoformat()
YESTERDAY = (date.today() - timedelta(days=1)).isoformat()

# 每条规则：坏样例（rel, 源码）× 好样例；rel 决定检测器的路径过滤是否放行。
SAMPLES: dict[str, tuple[list[tuple[str, str]], list[tuple[str, str]]]] = {
    "G-44": (
        [("backend/models.py",
          "class Order(Base):\n"
          "    __tablename__ = \"orders\"\n"
          "    status = Column(String(20), default=\"pending\", nullable=False)\n"
          "    note = Column(String, default=None)\n"
          "    created_at = Column(DateTime, default=datetime.now)\n")],
        [("backend/models.py",
          "class Order(Base):\n"
          "    __tablename__ = \"orders\"\n"
          "    status = Column(String(20), nullable=False)\n"
          "    note = Column(String, default=None)\n"
          "    created_at = Column(DateTime, default=datetime.now)\n")],
    ),
    "G-45": (
        [("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    payment_method: str = \"company\"\n"
          "    note: str = Field(default=\"无\")\n"),
         # 位置默认：pydantic 里 Field(<首参>, ...) 的首参就是 default，只认 default= 会整体逃过
         ("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    counter_account: str = Field(ACCOUNTS_PAYABLE, description=\"对方科目\")\n"),
         # 数字字面量顶替缺值同样是猜值
         ("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    quantity: int = Field(1)\n"),
         # 下划线开头的普通字段仍是模型字段，裸赋值照计（不能靠加 `_` 绕过）
         ("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    _internal_flag: bool = True\n")],
        [("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    payment_method: str\n"
          "    note: str = Field(default_factory=list)\n"
          "    memo: str | None = None\n"),
         # PrivateAttr 是 pydantic 私有属性，不在输入面，缺值无从落猜值
         ("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    _calendar_input: bool = PrivateAttr(default=True)\n"),
         # 空值形态是「保持为空」，不是猜值：豁免集必须受用例保护（豁免漂一次，"已归零"结论全错）
         ("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    memo: str = Field(default=\"\")\n"
          "    note: str = Field(None, description=\"备注\")\n"),
         # Ellipsis 是必填（不是默认值）
         ("backend/schemas/order.py",
          "class OrderCreate(BaseModel):\n"
          "    name: str = Field(..., description=\"名称\")\n"),
         # 类名集外的非空默认不进本计数（边界显式写在判据说明里）
         ("backend/schemas/order.py",
          "class OrderOut(BaseModel):\n"
          "    total: Decimal = Decimal(\"0\")\n")],
    ),
    "G-46": (
        [("backend/commands/demo.py",
          "@dataclass\n"
          "class ReverseCommand:\n"
          "    reason: str = \"冲红\"\n"
          "    count: int = 3\n")],
        [("backend/commands/demo.py",
          "@dataclass\n"
          "class ReverseCommand:\n"
          "    reason: str\n"
          "    count: int = 0\n"
          "    flag: bool = False\n"
          "    note: str = \"\"\n")],
    ),
    "G-47": (
        [("backend/crud/demo.py",
          "def total(items):\n"
          "    return sum(item.total_price_l1 or 0 for item in items)\n"
          "\n"
          "\n"
          "def cost(move):\n"
          "    return move.unit_cost_l2 or Decimal(\"0\")\n")],
        [("backend/crud/demo.py",
          "def total(order, fallback):\n"
          "    return order.total_price_l1 or fallback\n"
          "\n"
          "\n"
          "def cross(order):\n"
          "    return order.total_price_l1 or order.amount_l1\n"
          "\n"
          "\n"
          "def absent(payment):\n"
          "    return payment.amount_l1 or None\n")],
    ),
    # 原建账身份特许位已经真实撤销；相同历史形态继续作为 G-48 的反向回归样例。
    "G-48": (
        [("backend/crud/base.py",
          "def create_account(ctx):\n"
          "    taxpayer_type = ctx.get(\"taxpayer_type\", \"small_scale\")\n"
          "    return taxpayer_type\n")],
        [("backend/crud/base.py",
          "def create_account(ctx):\n"
          "    taxpayer_type = ctx.get(\"taxpayer_type\", None)\n"
          "    return taxpayer_type\n"
          "\n"
          "\n"
          "def note_only(ctx):\n"
          "    return ctx.get(\"note\", None)\n")],
    ),
}


def _violation(rule_id: str, path: str, line: int) -> rules.Violation:
    return rules.Violation(rule=rule_id, path=path, line=line, message="合成违规")


def _count_baseline(g44: int) -> rdt.FreezeBaseline:
    return rdt.FreezeBaseline(
        counts={"G-44": rdt.CountEntry(count=g44, note="测试计数")},
        items=())


def _item(rule_id: str = "G-47", file: str = "backend/crud/demo.py", line: int = 2,
          reason: str = "B 类：缺值是「不知道」", expires: str | None = None,
          doc_ref: str = "docs/架构/单一真相源原则.md §2.9") -> rdt.ItemEntry:
    return rdt.ItemEntry(file=file, line=line, rule=rule_id, reason=reason,
                         doc_ref=doc_ref, expires=expires or TOMORROW)


# ---------- 真实目录：冻结清单棘轮（quick 主入口） ----------


def test_freeze_register_ratchet_on_real_repo():
    """真实仓库上冻结清单 0 红灯：存量全部在册、基线结构合法、没有空壳条目。

    提示级（存量 shrink、条目到期）走 warnings 通道，不阻塞；红灯直接 fail，
    失败消息自带各规则「基线 vs 实测」进度摘要（result.notes）。
    """
    result = rdt.run_ratchet(REPO_ROOT)
    for message in result.warnings:
        warnings.warn(message, stacklevel=2)
    assert not result.failures, (
        "冻结清单棘轮红灯（基线只能变短；不许为消红改基线）：\n"
        + "\n".join([*result.failures, *result.notes]))


# ---------- 每条规则坏/好样例（与 test_guard 的 SAMPLES 纪律同款） ----------


def test_every_data_trust_rule_has_bad_and_good_samples():
    assert set(SAMPLES) == set(rdt.DATA_TRUST_DETECTORS), (
        f"冻结清单规则与样例不一致：缺 {set(rdt.DATA_TRUST_DETECTORS) - set(SAMPLES)}，"
        f"多 {set(SAMPLES) - set(rdt.DATA_TRUST_DETECTORS)}")


@pytest.mark.parametrize("rule_id", sorted(SAMPLES))
def test_data_trust_bad_samples_are_flagged(rule_id):
    for rel, source in SAMPLES[rule_id][0]:
        problems = [v for v in rdt.scan_freeze_source(rel, source, [rule_id]) if v.rule == rule_id]
        assert problems, f"{rule_id} 坏样例未报红：{rel}\n{source}"


@pytest.mark.parametrize("rule_id", sorted(SAMPLES))
def test_data_trust_good_samples_are_clean(rule_id):
    for rel, source in SAMPLES[rule_id][1]:
        problems = [v for v in rdt.scan_freeze_source(rel, source, [rule_id]) if v.rule == rule_id]
        assert not problems, f"{rule_id} 好样例误报：{[v.render() for v in problems]}"


def test_g45_position_default_gap_must_be_resolvable(tmp_path, monkeypatch):
    """位置默认的缺口登记必须查得回源文件里的同名字段；查不回即红（防退化成 allowlist）。"""
    probe = tmp_path / "backend" / "schemas" / "demo.py"
    probe.parent.mkdir(parents=True)
    probe.write_text(
        "class DemoCreate(BaseModel):\n"
        "    counter_account: str = Field(ACCOUNTS_PAYABLE)\n",
        encoding="utf-8")
    monkeypatch.setattr(rdt, "_G45_POSITION_DEFAULT_GAPS",
                        {("backend/schemas/demo.py", "counter_account"):
                         ("属 #251 范围", "docs/架构/单一真相源原则.md §2.9", "2026-12-31")})
    assert not rdt.g45_unresolvable_gaps(tmp_path)

    probe.write_text(
        "class DemoCreate(BaseModel):\n"
        "    counter_account: str = Field(..., description=\"必填\")\n",
        encoding="utf-8")
    problems = rdt.g45_unresolvable_gaps(tmp_path)
    assert problems and "查不到该字段的位置默认" in problems[0], problems


def test_g45_position_default_gap_requires_reason_and_expires(tmp_path, monkeypatch):
    """登记项缺 reason/doc_ref/expires 一律红：豁免必须带理由与自过期。"""
    probe = tmp_path / "backend" / "schemas" / "demo.py"
    probe.parent.mkdir(parents=True)
    probe.write_text(
        "class DemoCreate(BaseModel):\n"
        "    counter_account: str = Field(ACCOUNTS_PAYABLE)\n",
        encoding="utf-8")
    monkeypatch.setattr(rdt, "_G45_POSITION_DEFAULT_GAPS",
                        {("backend/schemas/demo.py", "counter_account"): ("", "", "")})
    problems = rdt.g45_unresolvable_gaps(tmp_path)
    assert problems and "reason/doc_ref/expires" in problems[0], problems

def test_g48_uses_the_same_detector_as_g40_without_sanctions():
    """G-48 与 G-40 是同一判据：G-40 豁免位上 G-48 必报，两规则其余命中应一致。"""
    rel, source = SAMPLES["G-48"][0][0]
    g48 = rdt.scan_freeze_source(rel, source, ["G-48"])
    assert g48
    actual_g40 = list(rules._detect_g40(rel, ast.parse(source)))
    assert [v.message for v in actual_g40] == [v.message for v in g48]
    # 只在合成调用中注入该旧形态的特许投影；生产登记仍为空。
    g40_sanctioned = list(rules._detect_g40(
        rel, ast.parse(source), sanctions=frozenset({(rel, "taxpayer_type")})))
    assert g48 and not g40_sanctioned, "合成特许位上 G-40 应豁免、G-48 应报红"
    assert g48[0].message == (
        "缺 taxpayer_type 时猜业务值 'small_scale'，属兜底分支；缺值请显式要求或抛 "
        "BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)")


# ---------- 棘轮四条规则（计数层，注入式单测） ----------


def test_count_growth_is_red():
    result = rdt.run_ratchet(
        REPO_ROOT, baseline=_count_baseline(1),
        violations={"G-44": [_violation("G-44", "backend/models.py", 1),
                             _violation("G-44", "backend/models.py", 2)]})
    assert any("grew from 1 to 2" in f for f in result.failures), result.failures


def test_count_shrink_warns_and_does_not_fail():
    result = rdt.run_ratchet(
        REPO_ROOT, baseline=_count_baseline(2),
        violations={"G-44": [_violation("G-44", "backend/models.py", 1)]})
    assert not result.failures
    assert any("shrank from 2 to 1" in w for w in result.warnings), result.warnings


def test_count_zero_warns_to_remove_entry():
    result = rdt.run_ratchet(REPO_ROOT, baseline=_count_baseline(1), violations={"G-44": []})
    assert not result.failures
    assert any("删除基线 counts 条目" in w for w in result.warnings), result.warnings


def test_unregistered_count_rule_with_violations_is_red():
    result = rdt.run_ratchet(REPO_ROOT, baseline=rdt.FreezeBaseline(counts={}, items=()),
                             violations={"G-44": [_violation("G-44", "backend/models.py", 1)]})
    assert any("do NOT add it to the baseline" in f for f in result.failures), result.failures


# ---------- 条目层：不在册红 / 空壳红 / 到期提示 ----------


def test_item_violation_not_in_baseline_is_red():
    baseline = rdt.FreezeBaseline(counts={}, items=(_item(line=2),))
    violations = {"G-47": [_violation("G-47", "backend/crud/demo.py", 2),
                           _violation("G-47", "backend/crud/demo.py", 9)]}
    result = rdt.run_ratchet(REPO_ROOT, baseline=baseline, violations=violations)
    assert any("not in baseline" in f and "backend/crud/demo.py:9" in f
               for f in result.failures), result.failures


def test_item_violation_in_other_file_is_red():
    baseline = rdt.FreezeBaseline(counts={}, items=(_item(file="backend/crud/demo.py"),))
    violations = {"G-47": [_violation("G-47", "backend/services/other.py", 4)]}
    result = rdt.run_ratchet(REPO_ROOT, baseline=baseline, violations=violations)
    assert any("not in baseline" in f and "backend/services/other.py:4" in f
               for f in result.failures), result.failures


def test_stale_item_is_red():
    """在册违规消失 → 红（基线只能变短；只提示会留空壳条目供新违规藏身）。"""
    baseline = rdt.FreezeBaseline(counts={}, items=(_item(),))
    result = rdt.run_ratchet(REPO_ROOT, baseline=baseline, violations={"G-47": []})
    assert any("删除该条目" in f and "backend/crud/demo.py" in f
               for f in result.failures), result.failures


def test_expired_item_is_red():
    """到期仍存活的条目 → 红：到期日不是提示，是「这条豁免已失效」的硬边界。

    与 pre_commit_check 的 import-linter 基线条目同口径（那边已是 ok=False）；
    只提示会留下一条永不处理的豁免，等于静默续期。
    """
    baseline = rdt.FreezeBaseline(counts={}, items=(_item(expires=YESTERDAY),))
    violations = {"G-47": [_violation("G-47", "backend/crud/demo.py", 2)]}
    result = rdt.run_ratchet(REPO_ROOT, baseline=baseline, violations=violations)
    assert any("到期" in f and "backend/crud/demo.py" in f for f in result.failures), result.failures
    assert not result.warnings, result.warnings


def test_renewed_item_is_green():
    """把到期日续到未来 → 绿（正对照：红只由「已过期」触发，不是由「有条目」触发）。"""
    baseline = rdt.FreezeBaseline(counts={}, items=(_item(expires=TOMORROW),))
    violations = {"G-47": [_violation("G-47", "backend/crud/demo.py", 2)]}
    result = rdt.run_ratchet(REPO_ROOT, baseline=baseline, violations=violations)
    assert not result.failures, result.failures


def test_removing_expired_item_is_green():
    """把过期条目删掉（欠账真实烧尽）→ 绿；空壳检查另由 stale 用例覆盖。"""
    baseline = rdt.FreezeBaseline(counts={}, items=())
    result = rdt.run_ratchet(REPO_ROOT, baseline=baseline, violations={"G-47": []})
    assert not result.failures, result.failures


# ---------- 基线文件结构校验（防「安静地加条目」，验收标准 4） ----------


def _write_baseline(tmp_path: Path, payload: str) -> rdt.FreezeBaseline:
    (tmp_path / "tests" / "guard").mkdir(parents=True)
    target = tmp_path / "tests" / "guard" / "baseline_data_trust.json"
    target.write_text(payload, encoding="utf-8")
    return rdt.load_baseline(tmp_path)


FULL_ITEM = ('{"file": "backend/crud/demo.py", "line": 2, "rule": "G-47", '
             '"reason": "B 类：缺值是「不知道」", '
             '"doc_ref": "docs/架构/单一真相源原则.md §2.9", "expires": "%s"}' % TOMORROW)


def test_item_missing_reason_is_red(tmp_path):
    payload = ('{"counts": {}, "items": [{"file": "backend/crud/demo.py", "line": 2, '
               '"rule": "G-47", "doc_ref": "docs/架构/单一真相源原则.md §2.9", '
               '"expires": "%s"}]}' % TOMORROW)
    with pytest.raises(rdt.FreezeBaselineError, match="reason"):
        _write_baseline(tmp_path, payload)


def test_item_missing_doc_ref_and_expires_is_red(tmp_path):
    payload = ('{"counts": {}, "items": [{"file": "backend/crud/demo.py", "line": 2, '
               '"rule": "G-47", "reason": "B 类：缺值是「不知道」"}]}')
    with pytest.raises(rdt.FreezeBaselineError) as excinfo:
        _write_baseline(tmp_path, payload)
    assert "doc_ref" in str(excinfo.value) and "expires" in str(excinfo.value)


def test_item_with_unknown_field_is_red(tmp_path):
    """拼错字段名（reasion）不能静默通过：多出未知字段一律红。"""
    item = json.loads(FULL_ITEM)
    item["reasion"] = item.pop("reason")
    payload = json.dumps({"counts": {}, "items": [item]}, ensure_ascii=False)
    with pytest.raises(rdt.FreezeBaselineError, match="恰为"):
        _write_baseline(tmp_path, payload)


def test_g47_item_reason_without_ab_classification_is_red(tmp_path):
    payload = ('{"counts": {}, "items": [{"file": "backend/crud/demo.py", "line": 2, '
               '"rule": "G-47", "reason": "欠着", '
               '"doc_ref": "docs/架构/单一真相源原则.md §2.9", "expires": "%s"}]}' % TOMORROW)
    with pytest.raises(rdt.FreezeBaselineError, match="A 类/B 类"):
        _write_baseline(tmp_path, payload)


def test_item_with_bad_expires_is_red(tmp_path):
    payload = ('{"counts": {}, "items": [{"file": "backend/crud/demo.py", "line": 2, '
               '"rule": "G-47", "reason": "B 类：缺值是「不知道」", '
               '"doc_ref": "docs/架构/单一真相源原则.md §2.9", "expires": "尽快"}]}')
    with pytest.raises(rdt.FreezeBaselineError, match="ISO 日期"):
        _write_baseline(tmp_path, payload)


def test_item_pointing_to_missing_file_is_red(tmp_path):
    payload = ('{"counts": {}, "items": [{"file": "backend/crud/gone.py", "line": 2, '
               '"rule": "G-47", "reason": "B 类：缺值是「不知道」", '
               '"doc_ref": "docs/架构/单一真相源原则.md §2.9", "expires": "%s"}]}' % TOMORROW)
    with pytest.raises(rdt.FreezeBaselineError, match="不存在的文件"):
        _write_baseline(tmp_path, payload)


def test_item_with_unknown_rule_is_red(tmp_path):
    payload = ('{"counts": {}, "items": [{"file": "backend/crud/demo.py", "line": 2, '
               '"rule": "G-40", "reason": "B 类：缺值是「不知道」", '
               '"doc_ref": "docs/架构/单一真相源原则.md §2.9", "expires": "%s"}]}' % TOMORROW)
    with pytest.raises(rdt.FreezeBaselineError, match="条目层规则"):
        _write_baseline(tmp_path, payload)


def test_count_entry_missing_note_is_red(tmp_path):
    payload = '{"counts": {"G-44": {"count": 3}}, "items": []}'
    with pytest.raises(rdt.FreezeBaselineError, match="note"):
        _write_baseline(tmp_path, payload)


def test_count_entry_with_unknown_rule_is_red(tmp_path):
    payload = '{"counts": {"G-40": {"count": 3, "note": "x"}}, "items": []}'
    with pytest.raises(rdt.FreezeBaselineError, match="计数层规则"):
        _write_baseline(tmp_path, payload)


def test_baseline_schema_error_surfaces_as_ratchet_failure(tmp_path):
    """验收标准 4 的棘轮侧：基线条目缺 reason → run_ratchet 红灯（判据自身校验）。"""
    guard_dir = tmp_path / "tests" / "guard"
    guard_dir.mkdir(parents=True)
    (guard_dir / "baseline_data_trust.json").write_text(
        '{"counts": {}, "items": [{"file": "backend/crud/demo.py", "line": 2, "rule": "G-47", '
        '"doc_ref": "docs/架构/单一真相源原则.md §2.9", "expires": "%s"}]}' % TOMORROW,
        encoding="utf-8")
    result = rdt.run_ratchet(tmp_path)
    assert len(result.failures) == 1 and "校验失败" in result.failures[0]
