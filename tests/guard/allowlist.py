"""清理期豁免机制（burn-down），当前无生效条目。

规则（#46 方案 4.1）：
- 只有明确的清理期豁免才允许登记，存量违规必须带票号 + 原因；
- 新增违规（超出条目允许数量的部分）立即红；
- 每完成一张清理票，删除对应条目；违规已消失却留着条目也会红（防呆）；
- 全部清零后清空 `CLEANUP_ENTRIES`，规则保持永久 error。

登记入口只有 `CLEANUP_ENTRIES`：提交前检查（scripts/pre_commit_check.py）与
test_guard.py 的真实目录扫描都显式传给 `apply_allowlist`，不设全局默认豁免。
条目的 `rule` 必须是 rules.py 已定义的规则 ID（构造 CleanupEntry 时校验）。

max_count 用于免疫行号漂移：条目按「规则 + 路径」匹配，允许该路径最多
max_count 处违规；同一路径再多一处（新增违规）立即红。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_TICKET = re.compile(r"^#\d+$")


def _known_rule_ids() -> frozenset[str]:
    """延迟导入，避免 allowlist 模块加载时与 rules 形成循环依赖。"""
    from tests.guard import rules

    return rules.ALL_RULE_IDS


@dataclass(frozen=True)
class CleanupEntry:
    rule: str  # 规则 ID，如 "G-05"
    path: str  # 相对仓库根，POSIX 斜杠
    ticket: str  # 跟踪票号，形如 "#48"
    reason: str  # 为什么暂时允许
    max_count: int = 1  # 该路径允许的本规则违规上限

    def __post_init__(self):
        if not _TICKET.match(self.ticket):
            raise ValueError(f"allowlist 条目票号非法：{self.ticket!r}（需形如 '#48'）")
        if not self.reason.strip():
            raise ValueError(f"allowlist 条目缺原因：{self.rule} {self.path}")
        if self.max_count < 1:
            raise ValueError(f"max_count 必须 ≥1：{self.rule} {self.path}")
        if "\\" in self.path or self.path.startswith("/"):
            raise ValueError(f"path 必须是相对仓库根的 POSIX 路径：{self.path!r}")
        if self.rule not in _known_rule_ids():
            raise ValueError(f"allowlist 条目引用了未定义的规则：{self.rule!r}")


# 清理期豁免登记入口；当前为空，所有规则永久 error。
# H-5 空转断言存量（#120）：G-03 增补上线时的 40 处存量，burn-down 清零后删除条目。
CLEANUP_ENTRIES: tuple[CleanupEntry, ...] = (
    CleanupEntry(rule="G-03", path="tests/integration/test_business_todos.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=4),
    CleanupEntry(rule="G-03", path="tests/integration/test_product_acceptance.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=1),
    CleanupEntry(rule="G-03", path="tests/integration/test_report_template.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=1),
    CleanupEntry(rule="G-03", path="tests/integration/test_review_asset_tax.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=3),
    CleanupEntry(rule="G-03", path="tests/integration/test_xingwang_scenario.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=3),
    CleanupEntry(rule="G-03", path="tests/integration/test_会计准则校验.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=10),
    CleanupEntry(rule="G-03", path="tests/integration/test_全面硬编码验证.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=8),
    CleanupEntry(rule="G-03", path="tests/integration/test_半年业务模拟.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=1),
    CleanupEntry(rule="G-03", path="tests/invariants/test_enforce_rules.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=3),
    CleanupEntry(rule="G-03", path="tests/isolation/test_bootstrap_probe.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=1),
    CleanupEntry(rule="G-03", path="tests/unit/test_inventory_classification_truth.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=1),
    CleanupEntry(rule="G-03", path="tests/unit/test_mcp_error_codes.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=3),
    CleanupEntry(rule="G-03", path="tests/unit/test_reports_dual.py", ticket="#120", reason="H-5 空转断言存量，待新票逐处改显式前置断言", max_count=1),
)


# review 级规则的显式确认登记（#120）：violation.path 原样登记。
# 未登记的 review 级违规在 test_guard.py 中会红（显式确认制，不做静默警告）。
# 语义：确认"该形态合法"（如命令层/引擎层与 API 层的分层镜像同名测试）。
# 当前为空：G-30 上线即 0 命中（audit R-1 已收敛同名对，合法镜像均为类内方法）。
REVIEW_ACKNOWLEDGED: frozenset[tuple[str, str]] = frozenset()


def acknowledged(violations) -> tuple[list, list]:
    """返回 (未确认的 review 违规, 已确认的 review 违规)。error 级不在处理范围。"""
    unack, acked = [], []
    for violation in violations:
        if (violation.rule, violation.path) in REVIEW_ACKNOWLEDGED:
            acked.append(violation)
        else:
            unack.append(violation)
    return unack, acked


def apply_allowlist(violations, entries, stale_scope=None):
    """返回 (未豁免违规, 过期条目)。

    过期条目 = 登记的违规已不存在（票修完了却没删条目），调用方应报红。
    `entries` 由调用方显式传入（生产入口是 `CLEANUP_ENTRIES`）。
    `stale_scope` 是本次扫描实际覆盖的路径集合；给出时只对这些路径上的条目
    做过期判定——staged 部分扫描看不到范围外的文件，零命中不等于违规消失。
    """
    hits = {entry: 0 for entry in entries}
    kept = []
    for violation in violations:
        matched = next((e for e in entries if e.rule == violation.rule and e.path == violation.path), None)
        if matched is not None and hits[matched] < matched.max_count:
            hits[matched] += 1
            continue
        kept.append(violation)
    stale = [entry for entry, count in hits.items()
             if count == 0 and (stale_scope is None or entry.path in stale_scope)]
    return kept, stale
