"""真相源判据自动门禁（#155）——把 TS01~TS07 从「能手动跑」变成「红了不让过」

判据本体在 backend/lineage/registry.py validate_invariants()，扫描入口在
backend/truth_source_scanner.py（#204 起从 tests/invariants/ 移进后端包，让打包版
也拿得到）；本文件只接线，不复制判据语义，
违规文案也复用 scanner.render_violations()（位置 + rule_id + fix_hint 只有一份格式）。
接线前的状态是：test_lineage_registry.py:206 早就调过 validate_invariants()，但只留
TS01、其余算完即弃（TS05 另有一份手写判据在同文件 :169-196）；本门禁断言的是全量
ERROR 级为 0，且直接复用扫描器而不是再抄一份判据。

三层各占一条用例，再加统一入口的降级检查：
- 装饰器注册表（TS01~TS07；TS06=列元数据里的层级副本回来了，TS07=注释前缀与后缀冲突，
  两条都只看映射，不看声明）
- DSL 会计准则交叉校验（AS-08/09/10/14）
- 正则兜底扫描（TS001/TS002）

同一条链路现在在三个地方生效：quick 层（本文件，路径圈定见
scripts/run_test_layers.py 的 QUICK_TARGETS）、pre-commit
（scripts/pre_commit_check.py 的「真相源判据」段）、服务启动
（backend/main.py _run_truth_source_hard_constraints）。

绿灯的边界（后来人别把绿灯当「读侧已安全」）
--------------------------------------------
判据读的是**装饰器声明表**，不是函数体实际读了什么。所以这条门禁只能证明
「已声明的部分自洽」，证明不了「报表层没绕过引擎」。三处落差（#155 开工实测行号；
报表侧 6 处直读与 balance_sheet 的声明清理归 #159，落地后以那边为准）：
- 声明了但判据看不出绕过：crud/finance/balance_sheet.py:30-32 把 §2.3 的三个
  禁令字段（SaleOrder.total_price_l1 / PurchaseOrder.total_price_l1 /
  Expense.amount_l1，即用单据合计代替总账）声明成合法 @reads；
  crud/finance/tax_declarations.py:549 更松，声明了函数体里根本不读的 Expense.amount_l1。
- 读了但没声明，TS02 因此看不见：engine_ledger.py:128/137 直接读
  LedgerAccountBalance.balance_l4（经 LedgerSnapshot.bal() 供利润表/资产负债表消费），
  0 条 @reads。今天 TS02 是 0 违规，部分原因正是「没人声明」而不是「没人读」。
- TS02 现判据（registry.py:566-577）是「@reads 碰 L4 一律 ERROR」，不区分
  计算输入与报表查询。这是 2026-11-01 已定的地基口径：**保持严格，不收窄、
  不加 role="report_output" 免死金牌**（#204 改的是声明写法与列元数据判据，
  没有动这条口径），也**不要顺手给报表函数补 @reads**——#159 落地前补声明会
  立刻红 12+ 处；真被 TS02 拦住时，
  出口是改读 L2 聚合/引擎入口（提示文案里已列具体函数），删声明或改 tier 不算修复。

运行：pytest tests/invariants/test_truth_source_gate.py -v
"""
import logging

import pytest

import truth_source_scanner as scanner


@pytest.fixture(scope="module", autouse=True)
def populated_registry():
    """先跑一次注册表扫描，确保引擎模块已导入、@writes/@reads 已进表。

    破坏自检要往注册表里塞记录，不先加载会拿到空表（不依赖用例执行顺序）。
    """
    scanner.scan_registry()
    from lineage import REGISTRY
    return REGISTRY


def blocking_report(violations: list) -> str:
    """留下 ERROR 级并渲染成统一报告；空串代表门禁通过。

    断言针对报告字符串而不是违规 dict 列表，pytest 失败时不会再去 repr 一份
    被截断的原始结构，日志里只有人能直接照着改的那份格式。
    """
    return scanner.render_violations(scanner.error_violations(violations))


def test_注册表判据无error级违规():
    """TS01~TS07：validate_invariants() 不得返回 ERROR 级违规（含 TS02 L4 禁作输入）

    TS01~TS05 的口径是「已声明的 @reads/@writes 之间自洽」，未声明的读取拦不住，
    见模块文档串；TS06/TS07 不看声明、只看列映射本身（层级副本、注释前缀）。
    """
    report = blocking_report(scanner.scan_registry())
    assert not report, f"真相源判据发现 ERROR 级违规：\n\n{report}"


def test_dsl交叉校验无error级违规():
    """AS-08/09/10/14 与装饰器注册表交叉校验不得返回 ERROR 级违规"""
    report = blocking_report(scanner.scan_rules())
    assert not report, f"DSL 规则交叉校验发现 ERROR 级违规：\n\n{report}"


def test_正则兜底扫描无违规():
    """正则层（TS001/TS002）兜底：残留的 Truth Source Bypass 写法必须为 0 条

    这一层看的是函数体写法而不是声明表，正好补上注册表层「未声明就看不见」的缺口；
    代价是只覆盖已登记的两条反模式，不是通用读侧检查。
    """
    report = scanner.render_violations(scanner.scan_regex())
    assert not report, f"正则兜底扫描发现违规：\n\n{report}"


def test_统一入口不得静默降级(caplog):
    """引擎模块导入失败会让注册表变空、判据全绿：这种降级必须让门禁变红

    #204 起 scan() 对三层异常除了打日志，还各补一条 TS00 ERROR 违规——只打日志
    时「0 违规」证明不了枪里有线，现在违规表本身就是证据。本用例同时钉住
    健康路径不该产生任何 truth_source 日志（有日志就说明某一层没跑成）。
    """
    with caplog.at_level(logging.WARNING, logger="truth_source"):
        violations = scanner.scan()
    degraded = [r.getMessage() for r in caplog.records if r.name == "truth_source"]
    assert not degraded, "扫描器静默降级，判据未真正生效：\n" + "\n".join(degraded)
    assert scanner.registry_loaded(), "装饰器注册表为空：@writes/@reads 声明未加载，门禁形同失效"
    report = blocking_report(violations)
    assert not report, f"统一入口（pre-commit 与启动门禁同一调用）发现 ERROR 级违规：\n\n{report}"


def test_破坏自检_第二个writes必须触发TS01(monkeypatch, populated_registry):
    """接线有效性：给某 L2 字段临时加一个异类 writer（只改内存注册表），门禁必须变红"""
    from lineage import TIER_L2, WriteRecord

    target = next(w for w in populated_registry.writes
                  if w.tier == TIER_L2 and not w.is_derived)
    impostor = WriteRecord(
        field=target.field, tier=TIER_L2, source="engine",
        func_qualname="GhostEngine.write", func_module="ghost_engine",
    )
    monkeypatch.setattr(populated_registry, "_writes",
                        [*populated_registry.writes, impostor])

    report = blocking_report(scanner.scan_registry())
    assert "TS01" in report and target.field.path in report, (
        f"给 {target.field.path} 加了第二个 @writes，门禁报告里没有 TS01——接线失效。"
        f"当前报告：{report!r}"
    )
    assert "writers: " in report, f"门禁报告没列出 writer 定位，写者找不到改哪：{report!r}"
    assert "修复: " in report, f"门禁报告没带修复提示：{report!r}"


def test_破坏自检_l4字段被读必须触发TS02(monkeypatch, populated_registry):
    """接线有效性：声明一个读取 L4 派生缓存的 @reads，TS02 必须变红

    这正是本票的动机——新代码把 L4 缓存当计算输入时，接线前没有任何东西会报警。
    """
    from lineage import TIER_L4, ReadRecord

    target = next(w for w in populated_registry.writes if w.tier == TIER_L4)
    reader = ReadRecord(
        field=target.field, tier=TIER_L4, source="engine",
        func_qualname="GhostReport.read", func_module="ghost_report",
    )
    monkeypatch.setattr(populated_registry, "_reads",
                        [*populated_registry.reads, reader])

    report = blocking_report(scanner.scan_registry())
    assert "TS02" in report and target.field.path in report, (
        f"声明了读取 L4 字段 {target.field.path}，门禁报告里没有 TS02——接线失效。"
        f"当前报告：{report!r}"
    )
