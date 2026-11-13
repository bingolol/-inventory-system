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
TS01~TS07 与 AS-08/09/10 判的是**声明表自洽**：声明的写入/读取之间不矛盾。
函数体实际读了什么，声明层看不见——这一缺口由 TS003 体扫描补（#331）：扫描函数体
里 `<变量>.<列>_l4` 形态的属性读取（本地变量承载 ORM 实体，如 `cache.average_cost_l4`），
未声明、非写邻、非豁免即红；出口层经本地变量读 L4 列也在射程内。判据本体在
truth_source_scanner.scan_l4_body_reads()；确属要保留的历史形状在
truth_source_scanner.L4_BODY_READ_EXEMPTIONS 按 (模块, 函数限定名, 属性名) 登记 + 理由，
条目数有棘轮上限，形状消失条目即红。
出口层展示读取（§2.12）必须在 routers/commands 的装配函数上声明 @reads：
routers.bank_reconcile 三列、routers.inventory 两接口、routers.export /
routers.products / routers.fixed_assets 的装配函数都已声明
（test_出口层声明读L4展示值不判红 钉）。仍然不要顺手给报表函数补 @reads——
非出口层读 L4，声明本身就会被 TS02/AS-08 判红；真被拦住时，出口是改读
L2 聚合/引擎入口（提示文案里已列具体函数），删声明或改 tier 不算修复。
TS02 判据（registry.py 的 validate_invariants）按**作域**分层：
出口层（`lineage.SCOPES["export"]` = routers/ 与 commands/ 的响应/回执装配）允许
@reads 一个 L4 展示值，其余层读 L4 仍 ERROR。「L4 不参与计算」口径不变，
出口层放行的只是「把已算好的派生值装配出去展示」这种作域。
分层依据只有 SCOPES 这一张表，判据里不散写目录字符串；加豁免位要在表里加，
在判据里 `if "routers" in ...` 算违规写法。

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

    新代码把 L4 缓存当计算输入且做了声明时，声明层这条判据拦；未声明的读取
    由 TS003 体扫描拦（test_破坏自检_出口层未声明读L4列必须触发TS003 钉）。
    读方 ghost_report 不在出口层，所以这条判红不受出口层放行影响；出口层那一侧
    由 test_出口层声明读L4展示值不判红 钉。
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


#: 对账出口读的三个 L4 展示值：命令回执与 GET /api/bank/reconciliation 都装配它们
BANK_L4_DISPLAY_COLUMNS = (
    "BankReconciliation.book_balance_l4",
    "BankReconciliation.adjusted_book_l4",
    "BankReconciliation.adjusted_statement_l4",
)


def test_出口层声明读L4展示值不判红(populated_registry):
    """正向对照：出口层把 L4 派生值读出去展示是合法声明

    先钉「声明真在注册表里」：没有这一句，「没有 TS02」在声明压根没补的时候也是绿的。
    """
    for path in BANK_L4_DISPLAY_COLUMNS:
        modules = {r.func_module for r in populated_registry.readers_for(path)}
        assert {"routers.bank_reconcile", "commands.bank_reconcile"} <= modules, (
            f"{path} 的出口层 @reads 没登记（实际读方：{sorted(modules)}）——"
            f"血缘图上看不到谁在消费这个展示值")

    registry_report = blocking_report(scanner.scan_registry())
    assert not registry_report, f"出口层的展示读取被判红了：\n\n{registry_report}"
    rules_report = blocking_report(scanner.scan_rules())
    assert not rules_report, f"出口层的展示读取被 DSL 交叉校验判红了：\n\n{rules_report}"


def test_破坏自检_引擎层读同一个L4列必须仍红(monkeypatch, populated_registry):
    """反向对照：列相同、只有作域不同，必须还是 ERROR

    这条是防「借出口层豁免把判据整体放宽」的：判据要是退化成「L4 读取一律放行」，
    上面的正向用例照旧绿，只有这条会绿不起来。TS02 与 AS-08 两条判据都要红。
    """
    from lineage import TIER_L4, ReadRecord

    column = "BankReconciliation.adjusted_book_l4"
    export_read = next(r for r in populated_registry.reads
                       if r.field.path == column and r.in_export_scope)
    impostor = ReadRecord(
        field=export_read.field, tier=TIER_L4, source="engine",
        func_qualname="BankReconcileEngine._recalc_balances",
        func_module="engine_bank_reconcile",
    )
    monkeypatch.setattr(populated_registry, "_reads",
                        [*populated_registry.reads, impostor])

    registry_report = blocking_report(scanner.scan_registry())
    assert "TS02" in registry_report and column in registry_report, (
        f"引擎层（engine_bank_reconcile）读 {column} 没有 TS02——出口层豁免漏了分层：\n"
        f"{registry_report!r}")
    assert "engine_bank_reconcile" in registry_report, (
        f"TS02 没点出读方所在模块，改的人分不清是出口层还是引擎层：\n{registry_report!r}")

    rules_report = blocking_report(scanner.scan_rules())
    assert "AS-08" in rules_report and column in rules_report, (
        f"引擎层读 {column} 没有 AS-08——DSL 交叉校验那条没跟着分层：\n{rules_report!r}")


def test_出口层作域只有一张表且非出口层全档判红():
    """分层依据只能是 lineage.SCOPES：判据里不许散写目录字符串

    表本身要窄：除 routers/ 与 commands/ 之外一律不算出口层。engine/policy/services/
    crud/reports/mcp_server 都要落进「判红」那一侧，取值口径也在这里钉住。
    """
    from lineage import EXPORT_SCOPE, SCOPES, in_scope

    assert SCOPES[EXPORT_SCOPE] == ("routers", "commands"), (
        f"出口层作域被改宽了：{SCOPES}")

    assert in_scope("routers.bank_reconcile", EXPORT_SCOPE)
    assert in_scope("commands.orders._sale", EXPORT_SCOPE)
    for not_export in ("engine_bank_reconcile", "services.report_contract",
                       "crud.finance.balance_sheet", "reports.inventory",
                       "policy.entity_profile", "mcp_server.tools", ""):
        assert not in_scope(not_export, EXPORT_SCOPE), (
            f"{not_export!r} 被判成出口层了——它的 L4 读取会绕过 TS02/AS-08")


# ─── TS003 体扫描（#331）：未声明的 L4 属性读取 ───

def _declaration_sets(registry):
    """声明表的判定键集：reads/writers 各一组 (模块, 函数限定名, 字段路径)。"""
    reads = {(r.func_module, r.func_qualname, r.field.path) for r in registry.reads}
    writers = {(w.func_module, w.func_qualname, w.field.path) for w in registry.writes}
    return reads, writers


def test_体扫描全仓无未声明L4读取():
    """TS003 现役门禁：函数体经本地变量读 L4 列必须「已声明 / 写邻 / 豁免」三选一

    这层补注册表/DSL 只看声明表时看不见的缺口——出口层经本地变量
    （cache.average_cost_l4 形态）读 L4 列而没补 @reads，TS02/AS-08 都打不中。
    bank_reconcile 三列与 inventory 两接口的已声明展示读取、引擎对自己派生字段的
    旧值读，也由这条用例一并钉住不红。
    """
    violations = scanner.scan_l4_body_reads()
    assert not violations, "体扫描发现违规：\n" + scanner.render_violations(violations)


def test_破坏自检_出口层未声明读L4列必须触发TS003(populated_registry):
    """接线有效性：出口层经本地变量读 L4 列而未声明，体扫描必须红

    cache.average_cost_l4 形态正是 TS02/AS-08 的盲区：没有声明时两层都看不见，
    只有体扫描拦得住。
    """
    import ast

    reads, writers = _declaration_sets(populated_registry)
    tree = ast.parse(
        "def ghost_read(cache):\n"
        "    return cache.average_cost_l4\n"
    )
    violations = scanner._l4_body_violations(
        [("routers.ghost", "backend/routers/ghost.py", tree)],
        scanner._l4_attr_index(), reads, writers)
    report = scanner.render_violations(scanner.error_violations(violations))
    assert "TS003" in report and "average_cost_l4" in report, (
        f"出口层未声明的 L4 读取没有触发 TS003——接线失效。当前报告：{report!r}")
    assert "routers.ghost" in report, f"报告没点名读方模块：{report!r}"


def test_体扫描对已声明出口层读取放行(monkeypatch, populated_registry):
    """正向对照：同一形态补上 @reads 声明后体扫描放行

    没有这一句，「TS003 没报」在声明路径没接通时也是绿的。
    """
    import ast

    from lineage import FieldRef, TIER_L4, ReadRecord

    reader = ReadRecord(
        field=FieldRef("Inventory.average_cost_l4"), tier=TIER_L4, source="derived",
        func_qualname="ghost_read", func_module="routers.ghost",
    )
    monkeypatch.setattr(populated_registry, "_reads",
                        [*populated_registry.reads, reader])
    reads, writers = _declaration_sets(populated_registry)
    tree = ast.parse(
        "def ghost_read(cache):\n"
        "    return cache.average_cost_l4\n"
    )
    violations = scanner._l4_body_violations(
        [("routers.ghost", "backend/routers/ghost.py", tree)],
        scanner._l4_attr_index(), reads, writers)
    assert not violations, f"已声明读取被判红：{scanner.render_violations(violations)}"


def test_体扫描写邻读与writer旧值读放行(populated_registry):
    """两条内置放行的正向钉子：写邻读（本函数对该列有赋值）与同字段 writer 旧值读

    引擎增量推导读自己派生目标的旧值（new = old + delta）是合法形状：
    一条由 @writes/@derives 声明表放行，一条由同函数赋值放行。两条失守都会让
    engine_inventory/engine_ledger 的既有读取大面积红。
    """
    import ast

    reads, writers = _declaration_sets(populated_registry)
    writers = writers | {("engine_ghost", "ghost_writer", "Inventory.total_value_l4")}
    tree = ast.parse(
        "def ghost_writer(cache):\n"
        "    cache.quantity_l4 = cache.quantity_l4 + 1\n"
        "    return cache.total_value_l4\n"
    )
    violations = scanner._l4_body_violations(
        [("engine_ghost", "backend/engine_ghost.py", tree)],
        scanner._l4_attr_index(), reads, writers)
    assert not violations, f"写邻读/writer 旧值读被判红：{scanner.render_violations(violations)}"


def test_体扫描豁免条目生效且棘轮只减不增():
    """豁免登记口的正向与防退化：登记的形状放行；条目数不许超过棘轮上限

    豁免是「确认保留的历史形状」的登记处，不是 allowlist 的第二张脸：
    形状消失条目即红（test_体扫描豁免条目形状消失即红 钉），数量只减不增。
    """
    import ast

    tree = ast.parse(
        "class PersonalAdvance:\n"
        "    @property\n"
        "    def remaining_amount(self):\n"
        "        return self.paid_amount_l4\n"
    )
    violations = scanner._l4_body_violations(
        [("models", "backend/models.py", tree)], scanner._l4_attr_index(), set(), set())
    assert not violations, f"登记在案的豁免形状被判红：{scanner.render_violations(violations)}"

    assert len(scanner.L4_BODY_READ_EXEMPTIONS) <= scanner._TS003_EXEMPTION_RATCHET_MAX, (
        "豁免条目数涨过棘轮上限——新增豁免必须先论证并上调上限")


def test_体扫描豁免条目形状消失即红():
    """自过期防呆：豁免条目对应的读取形状不在源码（或已被其他规则放行）时必须红

    没有这一条，收编完的豁免条目会留成第二张 allowlist——豁免只在「形状还在且
    没有更好的放行路」时有效。
    """
    import ast

    tree = ast.parse("def unrelated():\n    return 1\n")
    violations = scanner._l4_body_violations(
        [("models", "backend/models.py", tree)], scanner._l4_attr_index(), set(), set())
    report = scanner.render_violations(scanner.error_violations(violations))
    assert "stale_exemption_entry" in report and "PersonalAdvance.remaining_amount" in report, (
        f"豁免条目形状消失没有判红——自过期防呆失效。当前报告：{report!r}")
