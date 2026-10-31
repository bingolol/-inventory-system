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
# H-5 空转断言存量（#120/#121）已全部消化：11 处改显式断言（过期条目删除），
# 6 处合法形态转 REVIEW_ACKNOWLEDGED 显式确认，不再走临时豁免。
CLEANUP_ENTRIES: tuple[CleanupEntry, ...] = ()


# review 级规则的显式确认登记（#120/#121）：violation.path 原样登记。
# 未登记的 review 级违规在 test_guard.py 中会红（显式确认制，不做静默警告）。
# 语义：确认"该形态合法"，逐条附原因。
REVIEW_ACKNOWLEDGED: frozenset[tuple[str, str]] = frozenset({
    # 环境门控：仅在外层验证进程注入变量时校验工作区标记，普通执行合理跳过
    ("G-03", "tests/integration/test_product_acceptance.py"),
    ("G-03", "tests/isolation/test_bootstrap_probe.py"),
    # 参数路径选择性准备：general=False 时不做身份切换（无对应操作即无断言）
    ("G-03", "tests/integration/test_review_asset_tax.py"),
    # else 分支靠 require_inventory_classification 无异常通过（隐式校验，无返回值可断言）
    ("G-03", "tests/unit/test_inventory_classification_truth.py"),
    # 条件性补货是测试准备步骤（库存不足才触发，补货响应有断言）
    ("G-03", "tests/integration/test_半年业务模拟.py"),
    # 参数分支：changed=report/template/date 各改一种输入，主断言（409）在分支外
    ("G-03", "tests/integration/test_report_template.py"),
})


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
