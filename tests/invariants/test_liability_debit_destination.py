"""#397 负债类科目借方余额必须有具名报表去处，且 DSL 与 crud 两条路径处理一致。

判据按 `account_codes.CHART_OF_ACCOUNTS` 全量扫负债类科目，不写死 2001：往科目表
加一个负债科目而报表没给它借方去处，这里就红。

「正常余额方向」从 #258 的唯一声明表 `domain.ledger_sign.CREDIT_NORMAL_TYPES` 派生，
本文件不另存方向表；负债族归属（liability / liability_payable / liability_advance）
与 `rules.runtime_checks.check_accounting_equation` 的负债侧分组同名同口径。

去处形态按 #296 先例：负债行只列正常方向（PositivePart），借方余额落到具名隐藏
字段并入流动资产合计，字段名标「性质待核」；不隐藏、不折 0 冒充。

权益类不在本判据的要求射程内：4103/4104/3004 的借方余额是亏损与未弥补亏损，负数
列示是准则要求的表达，按 #296 形态处理会让亏损不再冲减权益、资产同步虚增（见本票
报告）；3001/3002/3101 的借方余额去处待 bigboss 拍板。权益类只落清点快照。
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

# 贷方为正的科目里不属于负债族的三个族（权益 / 收入 / 资产备抵）。
NON_LIABILITY_CREDIT_NORMAL = frozenset({"equity", "income", "asset_contra"})

TIER_NAMED = "有具名去处"
TIER_NEGATIVE = "无去处（本科目行以负数显示）"
TIER_FOLDED = "折 0 隐藏（金额无处承载）"
TIER_UNREFERENCED = "无去处（报表未引用该科目）"


# ── 科目表派生 ──

def _liability_types():
    from domain.ledger_sign import CREDIT_NORMAL_TYPES
    return CREDIT_NORMAL_TYPES - NON_LIABILITY_CREDIT_NORMAL


def liability_chart_entries():
    from account_codes import CHART_OF_ACCOUNTS
    types = _liability_types()
    return [(code, name, atype) for code, name, atype in CHART_OF_ACCOUNTS
            if atype in types]


def equity_chart_entries():
    from account_codes import CHART_OF_ACCOUNTS
    return [(code, name, atype) for code, name, atype in CHART_OF_ACCOUNTS
            if atype == "equity"]


def _liability_codes():
    return [code for code, _name, _atype in liability_chart_entries()]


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


def _fields_covering(code):
    """按声明的编码与前缀口径，返回覆盖该科目的 BALANCE_SHEET 字段键。"""
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.dsl import Formula

    def _hit(codes, prefix_match):
        return any(c == code or (prefix_match and code.startswith(c)) for c in codes)

    def _source_hit(source):
        if source.formula == Formula.COMPOSITE:
            return any(_hit(part.codes, part.prefix_match) for part in source.parts)
        if source.formula in (Formula.CUM_BALANCE, Formula.CUM_CREDIT,
                              Formula.PERIOD_NET):
            return _hit(source.codes, source.prefix_match)
        return False

    return [f.key for f in BALANCE_SHEET if _source_hit(f.source)]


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


def _crud_balance_sheet(db):
    from crud.finance.balance_sheet import generate_balance_sheet
    return generate_balance_sheet(db, 1, REPORT_DATE)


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


def destination_violations(db, code, amount=DEBIT_AMOUNT):
    """跑一次报表，返回该科目借方余额去处判据的违规列表（空 = 合规）。"""
    _seed_liability_debit(db, code, amount)
    result = _dsl_balance_sheet(db)
    violations = []

    if not _fields_covering(code):
        violations.append(f"{code}：报表未引用该科目，借方余额无处可去")
        return violations

    tier = destination_tier(result, amount)
    if tier != TIER_NAMED:
        violations.append(f"{code}：借方余额 {amount} 去处为「{tier}」")

    if _q2(result["total_liabilities"]) != ZERO:
        violations.append(
            f"{code}：负债合计 {result['total_liabilities']} 非 0——借方余额靠负数负债凑平")

    assets = _q2(result["total_assets"])
    rhs = _q2(result["total_liabilities"]) + _q2(result["total_equity"])
    if assets != rhs:
        violations.append(f"{code}：资产 {assets} ≠ 负债+权益 {rhs}，借方余额被折 0 吞掉")

    return violations


# ═══════════════════════════════════════════════════════════════
# 一、方向派生来自 #258 唯一表
# ═══════════════════════════════════════════════════════════════

class TestDirectionDerivedFromLedgerSign:
    def test_负债族全部贷方为正(self):
        """负债类科目的正常余额方向由 domain.ledger_sign 唯一表给，不在本文件另存。"""
        from domain.ledger_sign import account_is_debit

        entries = liability_chart_entries()
        assert entries, "负债类科目表为空，判据失去分母"
        wrong = [(code, atype) for code, _name, atype in entries
                 if account_is_debit(atype)]
        assert not wrong, f"负债类科目被判为借方为正：{wrong}"

    def test_方向判据正反成对(self):
        """正对照：资产类借方为正；反对照：负债类贷方为正。"""
        from domain.ledger_sign import account_is_debit

        assert account_is_debit("asset") is True
        assert account_is_debit("liability") is False

    def test_负债族是贷方为正集合的子集(self):
        from domain.ledger_sign import CREDIT_NORMAL_TYPES

        assert _liability_types() <= CREDIT_NORMAL_TYPES


# ═══════════════════════════════════════════════════════════════
# 二、负债类科目逐个必须有具名去处（全量扫，不写死 2001）
# ═══════════════════════════════════════════════════════════════

class TestLiabilityDebitDestination:
    @pytest.mark.parametrize("code", _liability_codes())
    def test_负债科目借方余额有具名去处(self, db, bootstrap_db, code):
        violations = destination_violations(db, code)
        assert not violations, "\n".join(violations)

    def test_判据抓得住新增负债科目(self, db, bootstrap_db, monkeypatch):
        """往科目表加一个负债科目而报表没给它去处 → 红（证明判据不是写死 2001）。"""
        import account_codes
        from models_finance import Ledger, LedgerAccount, LedgerAccountBalance

        new_code, new_name, new_type = "2999", "判据新增负债科目", "liability"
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

        assert new_code in _liability_codes(), "新增科目没进判据扫描范围"
        violations = destination_violations(db, new_code)
        assert violations, "新增负债科目无去处却没报红，判据射程有洞"
        assert any("报表未引用该科目" in v for v in violations), violations


# ═══════════════════════════════════════════════════════════════
# 三、两条报表路径对同一余额处理一致
# ═══════════════════════════════════════════════════════════════

class TestDualPathConsistency:
    def test_负债借方余额两路径逐键一致(self, db, bootstrap_db):
        """同一账套同一日期：实收资本投入 + 每个负债科目一笔借方余额，两路径逐键对拍。

        权益侧只投实收资本：crud 路径结构性缺 3002 资本公积 / 3101 盈余公积 两行，
        属批次二报表路径统一，不在本票射程（见本票报告）。
        """
        from reports.definitions.balance_sheet import BALANCE_SHEET

        _post_cash(db, "inflow", "3001", "10000.00", 9100)
        for index, code in enumerate(_liability_codes(), start=1):
            _post_cash(db, "outflow", code, f"{100 + index}.00", 9100 + index)

        dsl = _dsl_balance_sheet(db)
        crud = _crud_balance_sheet(db)

        for key in ("total_assets", "total_liabilities", "total_liabilities_and_equity"):
            assert _q2(dsl[key]) == _q2(crud[key]), (
                f"{key}：DSL={dsl[key]} vs crud={crud[key]}")

        # 每个负债科目的负债行与具名去处字段，两路径都必须给出同一个数
        shared = set(dsl) & set(crud)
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

    def test_两路径都不得靠负数负债凑平(self, db, bootstrap_db):
        _post_cash(db, "inflow", "3001", "10000.00", 9200)
        for index, code in enumerate(_liability_codes(), start=1):
            _post_cash(db, "outflow", code, f"{200 + index}.00", 9200 + index)

        assert _q2(_dsl_balance_sheet(db)["total_liabilities"]) == ZERO
        assert _q2(_crud_balance_sheet(db)["total_liabilities"]) == ZERO


# ═══════════════════════════════════════════════════════════════
# 四、#296 形态命名与归位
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

# 权益类清点快照：去处待 bigboss 拍板（见本票报告），改动前先拍板再更新本表。
EXPECTED_EQUITY_TIERS = {
    "3001": TIER_NEGATIVE,   # 实收资本
    "3002": TIER_NEGATIVE,   # 资本公积
    "3004": TIER_NEGATIVE,   # 利润分配—未分配利润：借方余额=未弥补亏损
    "3101": TIER_NEGATIVE,   # 盈余公积
    "4103": TIER_NEGATIVE,   # 本年利润：借方余额=亏损，负数列示是准则要求
    "4104": TIER_NEGATIVE,   # 利润分配
}


class TestDestinationInventory:
    """逐科目清点表：负债类必须「有具名去处」；权益类钉当前状态（去处待拍板）。"""

    def test_权益清点表覆盖科目表全部权益科目(self):
        assert set(EXPECTED_EQUITY_TIERS) == {code for code, _n, _t in equity_chart_entries()}

    @pytest.mark.parametrize("code,expected_tier", sorted(EXPECTED_EQUITY_TIERS.items()))
    def test_权益科目借方余额清点(self, db, bootstrap_db, code, expected_tier):
        _seed_liability_debit(db, code, DEBIT_AMOUNT, source_id=9500)
        tier = destination_tier(_dsl_balance_sheet(db), DEBIT_AMOUNT)
        assert tier == expected_tier, (
            f"权益科目 {code} 清点档位变了（去处变更需先拍板并更新本快照）：实得 {tier}")
