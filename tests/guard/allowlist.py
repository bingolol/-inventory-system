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


# #48 已清空 G-05/G-20 存量；G-08 自 #52–#57 逐模块清理，仅剩 qiaoyou 三处
# test.setTimeout（用例总时长上限，不是等待不稳定），按 #57 登记豁免。
# #58 在全部清理完成后删除本常量。
CLEANUP_ALLOWLIST: tuple[CleanupEntry, ...] = (
    CleanupEntry(
        "G-08", "frontend/tests/e2e/qiaoyou-fresh-start.spec.js", "#57",
        "test.setTimeout(180000) 是用例总时长上限，不是固定等待；手工回放场景按票保留",
    ),
    CleanupEntry(
        "G-08", "frontend/tests/e2e/qiaoyou-full-replay.spec.js", "#57",
        "test.setTimeout(300000) 是用例总时长上限，不是固定等待；手工回放场景按票保留",
    ),
    CleanupEntry(
        "G-08", "frontend/tests/e2e/qiaoyou-real-data.spec.js", "#57",
        "test.setTimeout(120000) 是用例总时长上限，不是固定等待；手工回放场景按票保留",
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
