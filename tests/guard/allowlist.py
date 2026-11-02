"""清理期豁免与 review 级显式确认（burn-down），当前无生效条目。

规则（#46 方案 4.1）：
- 只有明确的清理期豁免才允许登记，存量违规必须带票号 + 原因；
- 新增违规（超出条目允许数量的部分）立即红；
- 每完成一张清理票，删除对应条目；违规已消失却留着条目也会红（防呆）；
- 全部清零后清空 `CLEANUP_ENTRIES`，规则保持永久 error。

两类登记入口：
- `CLEANUP_ENTRIES`：error 级清理期豁免，必须带票号 + 原因 + 烧毁计划；
  提交前检查（scripts/pre_commit_check.py）与 test_guard.py 的真实目录扫描
  都显式传给 `apply_allowlist`，不设全局默认豁免。
- `REVIEW_ACKNOWLEDGED`：仅 review 级规则的逐条显式确认；error 级即使登记
  也不会被 `acknowledged` 静默，只能走 `CLEANUP_ENTRIES` 或直接烧掉（#160）。
两类登记都有过期防呆：登记的违规已消失却没删条目，调用方应报红。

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


# 清理期豁免登记入口。
# H-5 空转断言存量（#120/#121）已全部消化：11 处改显式断言（过期条目删除）。
# #149 登记的三组存量（烧完必须删除条目，否则 apply_allowlist 报 stale）：
# - G-37 残值率默认值归 #153；G-38B 死求和归 #159；G-39 期间公式归 #152。
CLEANUP_ENTRIES: tuple[CleanupEntry, ...] = (
    CleanupEntry(
        rule="G-37", path="backend/models.py", ticket="#153",
        reason="固定资产残值率默认值 0.05 收归政策默认值真相源（#153）",
    ),
    CleanupEntry(
        rule="G-38B", path="backend/crud/finance/balance_sheet.py", ticket="#159",
        reason="三处死求和 + 洗白 @reads，#159 改 L2 聚合后删除",
        max_count=3,
    ),
    CleanupEntry(
        rule="G-39", path="backend/accounting_guide/basics.py", ticket="#152",
        reason="季度标签手拼，收归 period.quarter_label",
        max_count=3,
    ),
    CleanupEntry(
        rule="G-39", path="backend/crud/finance/cwbb_xqykjzz.py", ticket="#152",
        reason="季度序号/季初手算，收归 period.quarter_of_month/quarter_start",
        max_count=2,
    ),
    CleanupEntry(
        rule="G-39", path="backend/crud/invoices.py", ticket="#152",
        reason="季初/季末手算，收归 period.quarter_start/quarter_end",
        max_count=2,
    ),
    CleanupEntry(
        rule="G-39", path="backend/engine_tax.py", ticket="#152",
        reason="季度序号/季末月手算，收归 period.quarter_of_month/is_quarter_end_month",
        max_count=2,
    ),
    CleanupEntry(
        rule="G-39", path="backend/engine_tax_check.py", ticket="#152",
        reason="季度序号手算，收归 period.quarter_of_month",
    ),
    CleanupEntry(
        rule="G-39", path="backend/routers/invoices.py", ticket="#152",
        reason="季初月手算，收归 period.quarter_start",
    ),
    CleanupEntry(
        rule="G-39", path="backend/routers/tax.py", ticket="#152",
        reason="季初/季末日手算，收归 period.quarter_start/quarter_end",
        max_count=2,
    ),
    CleanupEntry(
        rule="G-39", path="backend/routers/tax_declaration.py", ticket="#152",
        reason="季度标签手拼，收归 period.quarter_label",
    ),
    CleanupEntry(
        rule="G-39", path="backend/services/report_metrics.py", ticket="#152",
        reason="季初月反推，收归 period.quarter_start",
    ),
    CleanupEntry(
        rule="G-39", path="backend/services/report_precheck.py", ticket="#152",
        reason="季末月/标签手算，收归 period 唯一实现",
        max_count=3,
    ),
    CleanupEntry(
        rule="G-39", path="backend/services/report_trace.py", ticket="#152",
        reason="季初月反推，收归 period.quarter_start",
    ),
    CleanupEntry(
        rule="G-39", path="backend/services/vat_periods.py", ticket="#152",
        reason="季度标签手拼，收归 period.quarter_label",
    ),
    CleanupEntry(
        rule="G-39", path="mcp_server/resources.py", ticket="#152",
        reason="季度序号/季初月/季度月份手算，收归 period 唯一实现",
        max_count=3,
    ),
    CleanupEntry(
        rule="G-39", path="mcp_server/tools.py", ticket="#152",
        reason="季度序号手算，收归 period.quarter_of_month",
    ),
)


# review 级规则的显式确认登记（#120/#121）：violation.path 原样登记。
# 未登记的 review 级违规在 test_guard.py 中会红（显式确认制，不做静默警告）。
# 语义：确认"该形态合法"，逐条附原因；仅 review 级规则可登记，error 级一律
# 走 CLEANUP_ENTRIES（票号 + 原因 + 烧毁计划）或直接烧掉（#160）。
# 原 G-03 六条 error 级确认已全部改成显式断言烧掉，处置记录见
# tests/guard/baseline.md「REVIEW_ACKNOWLEDGED 存量处置」。
REVIEW_ACKNOWLEDGED: frozenset[tuple[str, str]] = frozenset()


def _rule_severity(rule_id: str) -> str:
    """延迟导入，避免 allowlist 模块加载时与 rules 形成循环依赖。"""
    from tests.guard import rules

    return rules.RULE_META[rule_id].severity


def acknowledged(violations, stale_scope=None) -> tuple[list, list, list]:
    """返回 (未确认违规, 已确认违规, 过期确认)。

    只有 review 级规则可被 `REVIEW_ACKNOWLEDGED` 确认；error 级即使登记也一律
    返回未确认——error 级只能走 `CLEANUP_ENTRIES` 或直接烧掉（#160）。
    过期确认 = 登记的 (rule, path) 在本次扫描中零命中（违规已消失却没删条目），
    调用方应报红。`stale_scope` 是本次扫描覆盖的路径集合；给出时只对这些路径上的
    条目做过期判定，语义与 `apply_allowlist` 一致。
    """
    unack, acked = [], []
    matched: set[tuple[str, str]] = set()
    for violation in violations:
        key = (violation.rule, violation.path)
        if key in REVIEW_ACKNOWLEDGED:
            matched.add(key)
            if _rule_severity(violation.rule) == "review":
                acked.append(violation)
                continue
        unack.append(violation)
    stale = [entry for entry in REVIEW_ACKNOWLEDGED
             if entry not in matched and (stale_scope is None or entry[1] in stale_scope)]
    return unack, acked, stale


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
