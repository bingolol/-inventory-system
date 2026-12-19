"""清理期豁免与 review 级显式确认（burn-down）。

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
# #149 登记的存量已全部烧尽：G-37 归 #153、G-38B 归 #159、G-39 归 #152。
# #217 登记的 G-40 存量（engine_journal 销售行 track_inventory 缺值走 falsy 分支）
# 已烧尽：改为显式判 None，缺标记与 False 不再混为一谈（过期条目删除）。
# #331 登记的 G-33 前端对象键集抄本（16 处，8 文件）：键位枚举了枚举值的界面标签/样式
# 映射表——值集本体已随 /api/enums 下发（选项由下发的值集 map 生成，缺标签回落原值，
# 不丢选项），字面量只承载界面文案；收编方向是标签随 /api/enums 下发后前端改读
# enumsStore，随下批前端改动逐文件烧掉。处置口径见 rules.py _detect_g33_js 注释。
_G33_JS_KEYSET_REASON = ("界面标签/样式映射表：键位枚举枚举值，值集同源走 /api/enums 下发，"
                         "字面量只承载界面文案（缺标签回落原值，不丢选项）；"
                         "收编方向：标签随 /api/enums 下发后改读 enumsStore")
CLEANUP_ENTRIES: tuple[CleanupEntry, ...] = (
    CleanupEntry("G-33", "frontend/src/components/FixedAssetsTab.vue", "#331",
                 f"资产状态标签键集（在用/停用/报废，属 ASSET_STATUS）。{_G33_JS_KEYSET_REASON}",
                 max_count=1),
    CleanupEntry("G-33", "frontend/src/components/IntakeBusiness.vue", "#331",
                 f"收件记录类型键集（purchase_order/sale_order/fixed_asset/expense）与"
                 f"非采购支用途标签键集（resale/service）。{_G33_JS_KEYSET_REASON}",
                 max_count=2),
    CleanupEntry("G-33", "frontend/src/components/StatusTag.vue", "#331",
                 f"状态→标签/样式键集：订单状态、收付款状态（unpaid/partial/paid）、"
                 f"开票状态（已开/未开/不需开）、收付款方式（company/private_advance×2）、"
                 f"费用功能分类。{_G33_JS_KEYSET_REASON}",
                 max_count=6),
    CleanupEntry("G-33", "frontend/src/utils/taxPayment.js", "#331",
                 f"缴款核实状态标签键集（pending/confirmed）。{_G33_JS_KEYSET_REASON}",
                 max_count=1),
    CleanupEntry("G-33", "frontend/src/views/FundTransactions.vue", "#331",
                 f"纳税人类型标签键集（small_scale/general）。{_G33_JS_KEYSET_REASON}",
                 max_count=1),
    CleanupEntry("G-33", "frontend/src/views/IntakeInbox.vue", "#331",
                 f"收件状态键集（pending/linked/posted，标签表与样式表各一份）。{_G33_JS_KEYSET_REASON}",
                 max_count=2),
    CleanupEntry("G-33", "frontend/src/views/PersonalAdvances.vue", "#331",
                 f"垫付还款状态键集（unpaid/partial/paid，标签表与样式表各一份）。{_G33_JS_KEYSET_REASON}",
                 max_count=2),
    CleanupEntry("G-33", "frontend/src/views/TaxReport.vue", "#331",
                 f"纳税人类型标签键集（general/small_scale）。{_G33_JS_KEYSET_REASON}",
                 max_count=1),
)


# review 级规则的显式确认登记（#120/#121）：violation.path 原样登记。
# 未登记的 review 级违规在 test_guard.py 中会红（显式确认制，不做静默警告）。
# 语义：确认"该形态合法"，逐条附原因；仅 review 级规则可登记，error 级一律
# 走 CLEANUP_ENTRIES（票号 + 原因 + 烧毁计划）或直接烧掉（#160）。
# 原 G-03 六条 error 级确认已全部改成显式断言烧掉，处置记录见
# tests/guard/baseline.md「REVIEW_ACKNOWLEDGED 存量处置」。
#
# G-30 跨文件同名测试：以下两对确认是**分层镜像**，不是复制粘贴的重复用例——
# 同名是因为它们验证同一个业务事实，而两侧覆盖的层次不同，任一侧删掉都会
# 留下未被验证的路径：
#   · 候选期读数 vs 已核读数：一侧只覆盖「单期九月」，另一侧在同样流程上
#     追加了客户拆分、跨期边界、供应商付款后读数与未证实期的 needs_review
#     断言（证据不足时四项金额必须为 None，不能按 0 报结清）。
#   · stdio 传输 vs 直连 SDK：一侧走 audit_transport_context.fresh 的进程内
#     传输，另一侧走 create_connected_server_and_client_session 直连，用来分别
#     钉住「真走 stdio 协议」与「工具参数校验」两条路径。
REVIEW_ACKNOWLEDGED: frozenset[tuple[str, str]] = frozenset({
    ("G-30", "tests/integration/test_direct_bank_period_candidate.py vs "
             "tests/integration/test_partner_september_receipt_for_august_sale_local.py"),
    ("G-30", "tests/integration/test_direct_bank_period_split_read_local.py vs "
             "tests/integration/test_split_period_local.py"),
})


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
