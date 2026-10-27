"""清理期白名单（burn-down，#47）。

规则（#46 方案 4.1）：
- 存量违规必须在这里登记（票号 + 原因）才能豁免；
- 新增违规（超出条目允许数量的部分）立即红；
- 每完成一张清理票，删除对应条目；违规已消失却留着条目也会红（防呆）；
- 全部清零后删除 CLEANUP_ALLOWLIST，规则保持永久 error。

max_count 用于免疫行号漂移：条目按「规则 + 路径」匹配，允许该路径最多
max_count 处违规；同一路径再多一处（新增违规）立即红。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_TICKET = re.compile(r"^#\d+$")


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


# 当前存量（随清理票推进删除；清零后整个常量删除）：
CLEANUP_ALLOWLIST: tuple[CleanupEntry, ...] = (
    CleanupEntry(
        rule="G-05",
        path="frontend/tests/e2e/products.spec.js",
        ticket="#48",
        reason="test.skip() 无 reason（条件跳过缺 SKU 场景），随 #48 补 reason 后删除本条",
    ),
    CleanupEntry(
        rule="G-20",
        path="frontend/tests/e2e/debug-row.spec.js",
        ticket="#48",
        reason="调试 spec 残留，随 #48 删除该文件后删除本条",
    ),
)


def apply_allowlist(violations, entries=CLEANUP_ALLOWLIST):
    """返回 (未豁免违规, 过期条目)。

    过期条目 = 登记的违规已不存在（票修完了却没删条目），调用方应报红。
    """
    hits = {entry: 0 for entry in entries}
    kept = []
    for violation in violations:
        matched = next((e for e in entries if e.rule == violation.rule and e.path == violation.path), None)
        if matched is not None and hits[matched] < matched.max_count:
            hits[matched] += 1
            continue
        kept.append(violation)
    stale = [entry for entry, count in hits.items() if count == 0]
    return kept, stale
