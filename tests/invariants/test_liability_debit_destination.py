"""负债类与权益类科目借方余额必须有具名报表去处，且 DSL 与 crud 两条路径处理一致。

判据按 `account_codes.CHART_OF_ACCOUNTS` 全量扫负债类 + 权益类科目，不写死 2001：
往科目表加一个负债或权益科目而报表没给它借方去处，这里就红。

「正常余额方向」从唯一声明表 `domain.ledger_sign.CREDIT_NORMAL_TYPES` 派生，
本文件不另存方向表。负债族归属（liability / liability_payable / liability_advance）
与 `rules.runtime_checks.check_accounting_equation` 的负债侧分组同名同口径。

去处分两族，分类只从 `account_codes.LOSS_CARRYING_EQUITY_CODES` 取，不在本文件另写：

- 负债类 + 资本类权益科目（实收资本 / 资本公积 / 盈余公积）：借方余额是对他人的债权，
  按既有先例重分类到资产侧——负债/权益行只列正常方向（PositivePart），借方部分落到
  具名隐藏字段并入流动资产合计，字段名标「性质待核」；不隐藏、不折 0 冒充。
- 累计损益类权益科目（本年利润 / 利润分配 / 利润分配—未分配利润）：借方余额是亏损，
  不是对任何人的债权，以负数列示于权益侧。重分类到资产侧会把亏损变成资产，资产与
  权益同时虚增一个亏损额。

收入（income）与资产备抵（asset_contra）虽同属贷方为正，但不在资产负债表负债/权益
侧的科目余额行上（损益类经 period_profit 合成、备抵经 Negate 并入资产），不在本判据
射程内。
"""
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

REPORT_DATE = "2026-06-30"
DEBIT_AMOUNT = Decimal("800.00")
ZERO = Decimal("0.00")

# 贷方为正的科目里不在资产负债表负债/权益侧的两个族：损益类收入、资产备抵。
NON_BS_CREDIT_NORMAL = frozenset({"income", "asset_contra"})

TIER_NAMED = "有具名去处"
TIER_NEGATIVE = "无去处（本科目行以负数显示）"
TIER_FOLDED = "折 0 隐藏（金额无处承载）"


def _loss_carrying_equity_codes():
    from account_codes import LOSS_CARRYING_EQUITY_CODES
    return LOSS_CARRYING_EQUITY_CODES


# ── 科目表派生 ──

def _scanned_types():
    from domain.ledger_sign import CREDIT_NORMAL_TYPES
    return CREDIT_NORMAL_TYPES - NON_BS_CREDIT_NORMAL


def scanned_chart_entries():
    """判据射程：负债类 + 权益类（全部贷方为正且落在 BS 负债/权益侧）。"""
    from account_codes import CHART_OF_ACCOUNTS
    types = _scanned_types()
    return [(code, name, atype) for code, name, atype in CHART_OF_ACCOUNTS
            if atype in types]


def _scanned_codes():
    return [code for code, _name, _atype in scanned_chart_entries()]


# ── 报表声明读取 ──

def _total_assets_deps():
    """total_assets 的 SUM_FIELDS 传递依赖闭包（不含 total_assets 自身）。"""
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.dsl import Formula

    by_key = {f.key: f for f in BALANCE_SHEET}
    seen, stack = set(), ["total_assets"]
    while stack:
        key = stack.pop()
        if key in seen or key not in by_key:
            continue
        seen.add(key)
        source = by_key[key].source
        if source.formula == Formula.SUM_FIELDS:
            stack.extend(source.deps)
    seen.discard("total_assets")
    return seen


def _total_liabilities_deps():
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.dsl import Formula

    by_key = {f.key: f for f in BALANCE_SHEET}
    seen, stack = set(), ["total_liabilities", "total_equity"]
    while stack:
        key = stack.pop()
        if key in seen or key not in by_key:
            continue
        seen.add(key)
        source = by_key[key].source
        if source.formula == Formula.SUM_FIELDS:
            stack.extend(source.deps)
    return seen


def _source_covers(source, code):
    from reports.dsl import Formula

    def _hit(codes, prefix_match):
        return any(c == code or (prefix_match and code.startswith(c)) for c in codes)

    if source.formula == Formula.COMPOSITE:
        return any(_hit(part.codes, part.prefix_match) for part in source.parts)
    if source.formula in (Formula.CUM_BALANCE, Formula.CUM_CREDIT, Formula.PERIOD_NET):
        return _hit(source.codes, source.prefix_match)
    return False


def _fields_covering(code):
    """按声明的编码与前缀口径，返回覆盖该科目的 BALANCE_SHEET 字段键。"""
    from reports.definitions.balance_sheet import BALANCE_SHEET

    return [f.key for f in BALANCE_SHEET if _source_covers(f.source, code)]


def _account_level_fields(code):
    """覆盖该科目且直接按科目余额取数的字段（不含 SUM_FIELDS 汇总行，避免重复计数）。"""
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.dsl import Formula

    return [f.key for f in BALANCE_SHEET
            if f.source.formula in (Formula.CUM_BALANCE, Formula.CUM_CREDIT,
                                    Formula.PERIOD_NET, Formula.COMPOSITE)
            and _source_covers(f.source, code)]


# ── 造数与跑报表 ──

def _post_cash(db, direction, counter_account, amount, source_id):
    from finance_integration import post_journal
    from operation_result import EntityType

    post_journal(db, 1, EntityType.CASH_FLOW, {
        "amount": Decimal(amount), "direction": direction,
        "flow_category": "operating", "counter_account": counter_account,
        "date": date(2026, 6, 30),
        "source_model": "cash_flow", "source_id": source_id,
    })
    db.commit()


def _seed_liability_debit(db, code, amount=DEBIT_AMOUNT, source_id=9001):
    """dr 科目 / cr 1002：该科目产生借方余额，账套其余部分为空。"""
    _post_cash(db, "outflow", code, amount, source_id)


def _dsl_balance_sheet(db):
    from crud.finance._snapshot import LedgerSnapshot
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.engine import ReportEngine
    from utils import end_of_day

    sn = LedgerSnapshot(db, 1, bs_cutoff=end_of_day(datetime(2026, 6, 30)))
    return ReportEngine().execute(BALANCE_SHEET, sn.balance_sheet_view())


def _independent_balance_sheet(db):
    """独立 SQL 第二意见：叶子字段取对账 SQL 值，汇总字段按 DSL 声明求和。"""
    from crud.finance._snapshot import LedgerSnapshot
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.dsl import Formula
    from reports.engine import ReportEngine
    from reports.reconcile import ReportReconciliation, values_for_reconcile
    from utils import end_of_day

    sn = LedgerSnapshot(db, 1, bs_cutoff=end_of_day(datetime(2026, 6, 30)))
    engine_result = ReportEngine().execute(BALANCE_SHEET, sn)
    recon = ReportReconciliation(db, sn, report_type="balance_sheet").reconcile(
        BALANCE_SHEET, values_for_reconcile(engine_result, BALANCE_SHEET))
    result = {f.key: f.sql_value for f in recon.fields
              if not f.skipped and f.sql_value is not None}
    for key, value in engine_result.items():
        result.setdefault(key, Decimal(str(value)))
    return result


def _q2(value):
    return Decimal(str(value)).quantize(Decimal("0.01"))


# ── 判据核心：借方余额去处 ──

def destination_tier(result, amount=DEBIT_AMOUNT):
    """按实跑结果给该科目借方余额的去处分档。"""
    assets_deps = _total_assets_deps()
    liabilities_deps = _total_liabilities_deps()
    if any(_q2(result[k]) == amount for k in assets_deps if k in result):
        return TIER_NAMED
    if any(_q2(result[k]) == -amount for k in liabilities_deps if k in result):
        return TIER_NEGATIVE
    return TIER_FOLDED


def _loss_family_violations(code, result, amount):
    """累计损益类：借方余额是亏损，必须以负数留在权益侧，不得进资产侧。"""
    violations = []
    assets_deps = _total_assets_deps()
    parked = [k for k in assets_deps if k in result and _q2(result[k]) == amount]
    if parked:
        violations.append(
            f"{code}：亏损被重分类到资产侧（{', '.join(sorted(parked))} = {amount}），"
            f"资产与权益同时虚增一个亏损额")
    if _q2(result["total_equity"]) != -amount:
        violations.append(
            f"{code}：权益合计 {result['total_equity']} ≠ -{amount}——亏损没有以负数留在权益侧")
    if _q2(result["total_liabilities"]) != ZERO:
        violations.append(f"{code}：负债合计 {result['total_liabilities']} 非 0")
    assets = _q2(result["total_assets"])
    rhs = _q2(result["total_liabilities"]) + _q2(result["total_equity"])
    if assets != rhs:
        violations.append(f"{code}：资产 {assets} ≠ 负债+权益 {rhs}")
    return violations


def destination_violations(db, code, amount=DEBIT_AMOUNT):
    """跑一次报表，返回该科目借方余额去处判据的违规列表（空 = 合规）。"""
    _seed_liability_debit(db, code, amount)
    result = _dsl_balance_sheet(db)

    if not _fields_covering(code):
        return [f"{code}：报表未引用该科目，借方余额无处可去"]

    if code in _loss_carrying_equity_codes():
        return _loss_family_violations(code, result, amount)

    violations = []
    tier = destination_tier(result, amount)
    if tier != TIER_NAMED:
        violations.append(f"{code}：借方余额 {amount} 去处为「{tier}」")

    # 账套只有这一笔借方余额：负债侧与权益侧合计都该是 0，出现非 0 就是靠负数凑平
    if _q2(result["total_liabilities"]) != ZERO:
        violations.append(
            f"{code}：负债合计 {result['total_liabilities']} 非 0——借方余额靠负数负债凑平")
    if _q2(result["total_equity"]) != ZERO:
        violations.append(
            f"{code}：权益合计 {result['total_equity']} 非 0——借方余额靠负数权益凑平")

    assets = _q2(result["total_assets"])
    rhs = _q2(result["total_liabilities"]) + _q2(result["total_equity"])
    if assets != rhs:
        violations.append(
            f"{code}：资产 {assets} ≠ 负债+权益 {rhs}——借方余额没有恰好落在一处")

    return violations


# ═══════════════════════════════════════════════════════════════
# 一、方向派生来自唯一表
# ═══════════════════════════════════════════════════════════════

class TestDirectionDerivedFromLedgerSign:
    def test_射程内科目全部贷方为正(self):
        """射程内科目（负债 + 权益）的正常余额方向由 domain.ledger_sign 唯一表给。"""
        from domain.ledger_sign import account_is_debit

        entries = scanned_chart_entries()
        assert entries, "射程内科目表为空，判据失去分母"
        wrong = [(code, atype) for code, _name, atype in entries
                 if account_is_debit(atype)]
        assert not wrong, f"射程内科目被判为借方为正：{wrong}"

    def test_方向判据正反成对(self):
        """正对照：资产类借方为正；反对照：负债类与权益类贷方为正。"""
        from domain.ledger_sign import account_is_debit

        assert account_is_debit("asset") is True
        assert account_is_debit("liability") is False
        assert account_is_debit("equity") is False

    def test_射程类型是贷方为正集合的子集(self):
        from domain.ledger_sign import CREDIT_NORMAL_TYPES

        assert _scanned_types() <= CREDIT_NORMAL_TYPES


# ═══════════════════════════════════════════════════════════════
# 二、负债类 + 权益类科目逐个必须有具名去处（全量扫，不写死 2001）
# ═══════════════════════════════════════════════════════════════

class TestDebitDestination:
    @pytest.mark.parametrize("code", _scanned_codes())
    def test_科目借方余额有具名去处(self, db, bootstrap_db, code):
        violations = destination_violations(db, code)
        assert not violations, "\n".join(violations)

    @pytest.mark.parametrize("new_code,new_type", [
        ("2999", "liability"),
        ("3999", "equity"),
    ])
    def test_判据抓得住新增科目(self, db, bootstrap_db, monkeypatch, new_code, new_type):
        """往科目表加一个负债/权益科目而报表没给它去处 → 红（证明判据不是写死 2001）。"""
        import account_codes
        from models_finance import Ledger, LedgerAccount, LedgerAccountBalance

        new_name = f"判据新增{new_type}科目"
        monkeypatch.setattr(
            account_codes, "CHART_OF_ACCOUNTS",
            list(account_codes.CHART_OF_ACCOUNTS) + [(new_code, new_name, new_type)])

        ledger = db.query(Ledger).first()
        la = LedgerAccount(ledger_id=ledger.id, code=new_code, name=new_name,
                           account_type=new_type, is_leaf=True, is_active=True)
        db.add(la)
        db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=la.id, balance_l4=0,
                                    debit_total_l4=0, credit_total_l4=0))
        db.commit()

        assert new_code in _scanned_codes(), "新增科目没进判据扫描范围"
        violations = destination_violations(db, new_code)
        assert violations, f"新增 {new_type} 科目无去处却没报红，判据射程有洞"
        assert any("报表未引用该科目" in v for v in violations), violations


# ═══════════════════════════════════════════════════════════════
# 三、两条报表路径对同一余额处理一致
# ═══════════════════════════════════════════════════════════════

class TestDualPathConsistency:
    def test_借方余额两路径逐键一致(self, db, bootstrap_db):
        """同一账套同一日期：实收资本投入 + 射程内每个科目一笔借方余额，两路径逐键对拍。"""
        from reports.definitions.balance_sheet import BALANCE_SHEET
        from reports.dsl import Formula

        _post_cash(db, "inflow", "3001", "10000.00", 9100)
        for index, code in enumerate(_scanned_codes(), start=1):
            _post_cash(db, "outflow", code, f"{100 + index}.00", 9100 + index)

        dsl = _dsl_balance_sheet(db)
        crud = _independent_balance_sheet(db)

        # 只对拍叶子字段：汇总字段由 DSL 声明求和，独立 SQL 侧不复算聚合。
        leaf_keys = {f.key for f in BALANCE_SHEET
                     if f.source.formula != Formula.SUM_FIELDS}
        shared = (set(dsl) & set(crud)) & leaf_keys
        assert shared, "两条路径没有可比键，对拍恒真"
        drift = sorted(k for k in shared if _q2(dsl[k]) != _q2(crud[k]))
        assert not drift, "两路径逐键差异：" + ", ".join(
            f"{k}(DSL={dsl[k]}/crud={crud[k]})" for k in drift)

        # 对拍分母：crud 必须给出 DSL 声明的每一个具名去处字段
        parking_keys = {f.key for f in BALANCE_SHEET
                        if f.label and "借方余额" in f.label}
        assert parking_keys, "DSL 没有声明任何借方余额去处字段，对拍分母为 0"
        missing = parking_keys - set(crud)
        assert not missing, f"crud 路径缺具名去处字段：{sorted(missing)}"

    def test_两路径都不得靠负数凑平(self, db, bootstrap_db):
        """负债合计不得为负；权益侧的负数部分必须恰好等于构造时亏损类科目的借方余额之和。

        非亏损类科目若靠负数权益凑平，权益侧负数就会超过亏损类之和。
        """
        loss_codes = _loss_carrying_equity_codes()
        equity_codes = [c for c, _n, atype in scanned_chart_entries()
                        if atype == "equity"]
        _post_cash(db, "inflow", "3001", "10000.00", 9200)
        loss_total = ZERO
        for index, code in enumerate(_scanned_codes(), start=1):
            amount = Decimal(f"{200 + index}.00")
            _post_cash(db, "outflow", code, amount, 9200 + index)
            if code in loss_codes:
                loss_total += amount

        for path, result in (("DSL", _dsl_balance_sheet(db)),
                             ("独立SQL", _independent_balance_sheet(db))):
            if path == "DSL":
                assert _q2(result["total_liabilities"]) == ZERO, f"{path} 负债合计非 0"

            for code in equity_codes:
                if code in loss_codes:
                    continue
                for key in _account_level_fields(code):
                    value = _q2(result[key])
                    assert value >= ZERO, (
                        f"{path} 非亏损类权益科目 {code} 的行 {key}={value} 为负——"
                        f"靠负数权益凑平")

            loss_fields = {k for c in loss_codes for k in _account_level_fields(c)}
            negative = sum((-_q2(result[k]) for k in loss_fields
                            if _q2(result[k]) < ZERO), ZERO)
            assert _q2(negative) == _q2(loss_total), (
                f"{path} 权益侧负数 {negative} ≠ 亏损类借方余额之和 {loss_total}")


# ═══════════════════════════════════════════════════════════════
# 四、形态命名与归位
# ═══════════════════════════════════════════════════════════════

class TestParkingFieldNaming:
    def test_借方余额隐藏字段必须标性质待核(self):
        from reports.definitions.balance_sheet import BALANCE_SHEET

        offenders = [f.key for f in BALANCE_SHEET
                     if "借方余额" in (f.label or "") and "性质待核" not in f.label]
        assert not offenders, f"借方余额隐藏字段未标「性质待核」：{offenders}"

    def test_借方余额隐藏字段全部并入资产合计(self):
        """静态归位：每个「借方余额」隐藏字段都必须在 total_assets 的依赖链上。"""
        from reports.definitions.balance_sheet import BALANCE_SHEET

        parking_keys = {f.key for f in BALANCE_SHEET
                        if f.label and "借方余额" in f.label}
        assert parking_keys, "没有借方余额隐藏字段，本判据恒真"
        stray = parking_keys - _total_assets_deps()
        assert not stray, f"借方余额隐藏字段没并入资产合计：{sorted(stray)}"


# ═══════════════════════════════════════════════════════════════
# 五、逐科目清点表（负债 + 权益，可重跑）
# ═══════════════════════════════════════════════════════════════

class TestDestinationInventory:
    """逐科目清点表入口：声明层覆盖 + 覆盖两族；逐科目去处档位由
    `TestDebitDestination::test_科目借方余额有具名去处` 实跑断言（每个科目一个参数）。"""

    def test_每个科目都被报表引用(self):
        uncovered = [(code, name) for code, name, _atype in scanned_chart_entries()
                     if not _fields_covering(code)]
        assert not uncovered, f"报表未引用这些科目，借方余额无处可去：{uncovered}"

    def test_清点表覆盖负债与权益两族(self):
        types = {atype for _code, _name, atype in scanned_chart_entries()}
        assert {"liability", "liability_payable", "liability_advance",
                "equity"} <= types, f"清点表漏了科目族：{sorted(types)}"

    def test_清点表分母非零(self):
        assert scanned_chart_entries(), "清点表为空，判据恒真"


# ═══════════════════════════════════════════════════════════════
# 六、累计损益类：负数权益列示，不得重分类（正反成对）
# ═══════════════════════════════════════════════════════════════

class TestLossCarryingEquity:
    """亏损类正反成对：现行负数列示 → 绿；被重分类到资产侧 → 红。

    红的一侧靠 monkeypatch 把定义换成「PositivePart + 具名隐藏字段并入流动资产合计」，
    证明判据不是靠「不报错」自证。
    """

    def test_亏损类以负数列示为绿(self, db, bootstrap_db):
        for code in sorted(_loss_carrying_equity_codes()):
            assert not destination_violations(db, code), code

    def test_亏损类被重分类到资产侧必红(self, db, bootstrap_db, monkeypatch):
        import reports.definitions.balance_sheet as bs_def
        from reports.dsl import (Field, LEDGER_CREDIT, PositivePart,
                                 NegativePart, SUM_FIELDS)

        code = "4103"
        target = next(f for f in bs_def.BALANCE_SHEET if f.key == "current_year_profit")
        parked = Field("_mutated_loss_parking", "变异 parking",
                       source=LEDGER_CREDIT(target.source.codes),
                       transform=NegativePart(abs=True), visible=False)
        mutated = []
        for f in bs_def.BALANCE_SHEET:
            if f.key == "current_year_profit":
                mutated.append(Field(f.key, f.label, source=f.source,
                                     transform=PositivePart(), visible=f.visible))
            elif f.key == "total_current_assets":
                mutated.append(Field(
                    f.key, f.label,
                    source=SUM_FIELDS(list(f.source.deps) + [parked.key]),
                    visible=f.visible))
                mutated.append(parked)
            else:
                mutated.append(f)
        monkeypatch.setattr(bs_def, "BALANCE_SHEET", mutated)

        violations = destination_violations(db, code)
        assert violations, "亏损被重分类到资产侧却没报红，判据射程有洞"
        assert any("亏损被重分类到资产侧" in v for v in violations), violations

    def test_资本类权益科目重分类为绿(self, db, bootstrap_db):
        assert not destination_violations(db, "3001")


class TestLossCarryingEquityDeclaration:
    """分类声明本身：成员都是权益类科目，且 BS 上没有给它们做重分类。"""

    def test_声明成员都在账套里且是权益类(self):
        from account_codes import CHART_OF_ACCOUNTS

        types = {code: atype for code, _name, atype in CHART_OF_ACCOUNTS}
        missing = [c for c in _loss_carrying_equity_codes() if c not in types]
        assert not missing, f"LOSS_CARRYING_EQUITY_CODES 里有账套不存在的科目：{missing}"
        wrong = {c: types[c] for c in _loss_carrying_equity_codes()
                 if types[c] != "equity"}
        assert not wrong, f"LOSS_CARRYING_EQUITY_CODES 里有非权益类科目：{wrong}"

    def test_亏损类科目行没有重分类(self):
        from reports.definitions.balance_sheet import BALANCE_SHEET
        from reports.dsl import Formula

        by_key = {f.key: f for f in BALANCE_SHEET}
        offenders = []
        for code in sorted(_loss_carrying_equity_codes()):
            for key in _fields_covering(code):
                f = by_key[key]
                if f.transform is not None and f.transform.formula == Formula.POSITIVE_PART:
                    offenders.append(f"{code} → {key} 带 PositivePart")
                if "借方余额" in (f.label or ""):
                    offenders.append(f"{code} → {key} 标签含「借方余额」")
        assert not offenders, f"累计损益类科目被重分类：{offenders}"
