"""公式池差异测试（differential）——legacy 直算式与池内具名函数逐字段对拍。

切换标准（原报告阶段 4b）：同一批入参分别喂「改造前的手写算式」与「池内唯一实现」，
逐字段相等才准切换。本文件里的 legacy 表达式是被替换掉的写法的原样副本，
只作对拍基准，不作为生产实现。

对拍分档：
  A 引擎手写精度（cost_engine 三处）→ utils.price.quantize / quantize_to
  B 展示层减法（含税-税额、两个已算好的金额相减）→ utils.price.minus / without_tax_from
"""
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, ROUND_HALF_UP

import pytest

from accounting_guide.tax_modules import build_module_surcharge
from cost_engine import straight_line_depreciation, weighted_average
from engine_inventory import InventoryEngine
from models import Inventory, StockMove
from policy.surcharge_facts import SURCHARGE_HALVING_FACTOR, load_surcharge_facts
from policy.vat_facts import PolicyExpiredError
from reports.inventory import stock_components
from tests.factories import ensure_default_account, make_product
from utils import _d, Q2
from utils.price import minus, quantum, quantize, quantize_to, without_tax_from

Q2_LITERAL = Decimal("0.01")

MONEY_GRID = [
    Decimal("0"),
    Decimal("0.005"),
    Decimal("0.015"),
    Decimal("0.125"),
    Decimal("1"),
    Decimal("33.33"),
    Decimal("99.995"),
    Decimal("1234.5678"),
    Decimal("1000000.005"),
    Decimal("-0.015"),
]
QTY_GRID = [Decimal("1"), Decimal("2"), Decimal("3"), Decimal("7"), Decimal("12"), Decimal("97")]
PRECISION_GRID = [2, 3, 6, 8]


def legacy_weighted_average(total_qty, total_value, precision):
    """改造前 cost_engine 的原样写法（自拼量子字符串）。"""
    if total_qty <= 0:
        return Decimal("0")
    return (total_value / total_qty).quantize(
        Decimal("0." + "0" * (precision - 1) + "1"), rounding=ROUND_HALF_UP)


def legacy_straight_line_depreciation(original, useful_life, accumulated, salvage_rate):
    """改造前 cost_engine 的原样写法（手写 Decimal("0.01") 量子）。"""
    if useful_life <= 0:
        return Decimal("0")
    depreciable = (original * (Decimal("1") - salvage_rate)).quantize(
        Q2_LITERAL, rounding=ROUND_HALF_UP)
    monthly = (depreciable / useful_life).quantize(Q2_LITERAL, rounding=ROUND_HALF_UP)
    remaining = depreciable - accumulated
    if remaining <= 0:
        return Decimal("0")
    return min(monthly, remaining)


def legacy_quantize_money(value):
    """改造前展示层/引擎手写金额量化的原样写法。"""
    return value.quantize(Q2_LITERAL, rounding=ROUND_HALF_UP)


def legacy_minus(left, right):
    """改造前展示层手写的「两金额相减 + 量化」。"""
    return (left - right).quantize(Q2_LITERAL, rounding=ROUND_HALF_UP)


class TestEnginePrecisionPool:
    """A 档：加权平均成本——量子在池内生成，逐入参对拍。"""

    @pytest.mark.parametrize("precision", PRECISION_GRID)
    @pytest.mark.parametrize("qty", QTY_GRID)
    @pytest.mark.parametrize("value", MONEY_GRID)
    def test_weighted_average_matches_legacy(self, qty, value, precision):
        assert weighted_average(qty, value, precision) == legacy_weighted_average(
            qty, value, precision)

    @pytest.mark.parametrize("qty", [Decimal("0"), Decimal("-5")])
    def test_weighted_average_non_positive_qty_matches_legacy(self, qty):
        value = Decimal("100")
        assert weighted_average(qty, value) == legacy_weighted_average(qty, value, 6)

    def test_quantum_pool_matches_literal_for_reachable_digits(self):
        """量子生成对拍：生产可达位数（>=1）与手写字符串量子逐位相等。"""
        for digits in PRECISION_GRID + [1]:
            assert quantum(digits) == Decimal("0." + "0" * (digits - 1) + "1")

    def test_quantum_pool_fixes_degenerate_string_shape(self):
        """digits=0 时手写字符串量子会拼出 0.1（错量子）；池内按 10^-n 生成得 1。

        生产无 digits=0 调用点，此处钉住池口径，防止后续用字符串拼接替代。
        """
        assert quantum(0) == Decimal("1")
        assert quantize_to(Decimal("2.6"), 0) == Decimal("3")

    @pytest.mark.parametrize("original", MONEY_GRID)
    @pytest.mark.parametrize("useful_life,accumulated", [
        (1, Decimal("0")), (12, Decimal("0.01")), (60, Decimal("11300")),
        (60, Decimal("11400")), (24, Decimal("999999.99")),
    ])
    @pytest.mark.parametrize("salvage_rate", [Decimal("0"), Decimal("0.05"), Decimal("0.135")])
    def test_straight_line_matches_legacy(self, original, useful_life, accumulated, salvage_rate):
        assert straight_line_depreciation(original, useful_life, accumulated, salvage_rate) == \
            legacy_straight_line_depreciation(original, useful_life, accumulated, salvage_rate)

    def test_zero_useful_life_matches_legacy(self):
        got = legacy_straight_line_depreciation(Decimal("12000"), 0, Decimal("0"), Decimal("0.05"))
        assert straight_line_depreciation(Decimal("12000"), 0, Decimal("0"), Decimal("0.05")) == got


class TestSubtractionPool:
    """B 档：减法唯一实现——含税-税额 与 通用两金额相减逐入参对拍。"""

    @pytest.mark.parametrize("right", MONEY_GRID)
    @pytest.mark.parametrize("left", MONEY_GRID)
    def test_minus_matches_legacy(self, left, right):
        assert minus(left, right) == legacy_minus(left, right)

    @pytest.mark.parametrize("right", MONEY_GRID)
    @pytest.mark.parametrize("left", MONEY_GRID)
    def test_without_tax_from_matches_legacy(self, left, right):
        """BR-27 路径：含税-税额 的手写形态与池内实现等价。"""
        assert without_tax_from(left, right) == legacy_minus(left, right)

    def test_minus_accepts_float_and_str_inputs(self):
        """池内 _d() 统一 Decimal 化：与改造前显式 _d()/Decimal(str()) 形态同值。"""
        assert minus(100, "0.005") == legacy_minus(Decimal("100"), Decimal("0.005"))

    def test_quantize_matches_legacy_money_shape(self):
        for value in MONEY_GRID:
            assert quantize(value) == legacy_quantize_money(value)


def _legacy_inventory_value(inv):
    """改造前 routers/inventory.py:83 的现算形态（单价 × 数量，average_cost 假值返回 None）。"""
    return (inv.average_cost_l4 * inv.quantity_l4) if inv.average_cost_l4 else None


class TestInventoryTotalValueSource:
    """必修一对拍：现算「单价 × 数量」与引擎列 total_value_l4（真实凭证序列）。

    结论：除法保留 6 位后再乘不回原值，两条路径只在整除时相等；引擎列等于
    AS-03 的 Σ(方向 × StockMove.total_cost_l2)，所以切换后口径唯一且与账本一致。
    """

    @staticmethod
    def _seed(db, moves):
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)
        for index, (qty, unit_cost, move_date) in enumerate(moves, start=1):
            if qty > 0:
                engine.inbound(1, product.id, qty, unit_cost, "purchase", 100 + index,
                               move_date=move_date)
            else:
                engine.outbound(1, product.id, -qty, "sale", 200 + index,
                                move_date=move_date)
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        stock_moves = db.query(StockMove).filter(StockMove.product_id == product.id).all()
        return inv, stock_moves

    # 整除序列：单价 10.00，10 件
    DIVISIBLE = [(10, Decimal("10"), datetime(2026, 6, 1))]
    # 非整除序列：12 件 / 145 元 → 单价 12.083333（与 test_cost_engine 报告 C4 场景同形）
    NON_DIVISIBLE = [
        (10, Decimal("10"), datetime(2026, 6, 1)),
        (5, Decimal("16"), datetime(2026, 6, 2)),
        (-4, None, datetime(2026, 6, 3)),
        (1, Decimal("13"), datetime(2026, 6, 4)),
    ]

    @pytest.mark.parametrize("moves", [DIVISIBLE, NON_DIVISIBLE], ids=["divisible", "non_divisible"])
    def test_engine_column_equals_stock_move_sum(self, db, moves):
        """引擎列 = AS-03 求和：切换后的取数口径与账本折叠结果一致。"""
        inv, stock_moves = self._seed(db, moves)
        aggregates, _move_ids = stock_components(stock_moves)
        sum_total = aggregates[inv.product_id][1]
        assert inv.total_value_l4 == sum_total

    def test_divisible_case_two_paths_agree(self, db):
        """整除场景现算与引擎列逐分相等——切换不改这类用例的数值。"""
        inv, _moves = self._seed(db, self.DIVISIBLE)
        assert _legacy_inventory_value(inv) == inv.total_value_l4

    def test_non_divisible_case_legacy_recompute_drifts(self, db):
        """非整除场景现算偏低 4e-6：单价 6 位精度乘回数量补不回账面值。"""
        inv, _moves = self._seed(db, self.NON_DIVISIBLE)
        legacy = _legacy_inventory_value(inv)
        assert inv.quantity_l4 == 12
        assert inv.average_cost_l4 == Decimal("12.083333")
        assert inv.total_value_l4 == Decimal("145.00")
        assert legacy == Decimal("144.999996")
        assert legacy != inv.total_value_l4
        assert inv.total_value_l4 - legacy == Decimal("0.000004")

    def test_zero_cost_stock_legacy_returned_none(self, db):
        """单价为 0 时现算发 None；切换后按引擎列如实给值，不猜 0 也不伪造缺失。"""
        inv, _moves = self._seed(db, self.DIVISIBLE)
        inv.average_cost_l4 = Decimal("0")
        assert _legacy_inventory_value(inv) is None


def _legacy_surcharge(vat_payable_l1, halved, urban_tier, ref_date=None):
    """改造前 tax_modules.build_module_surcharge 的原样算式（展示层自带两份乘法副本）。"""
    facts = load_surcharge_facts(ref_date=ref_date, urban_tier=urban_tier)
    full_rate = facts.total_rate
    if halved:
        if facts.halving_factor is None:
            raise PolicyExpiredError("SURCHARGE_HALVING_FACTOR",
                                     SURCHARGE_HALVING_FACTOR.effective_to, facts.ref_date)
        halving = facts.halving_factor
    else:
        halving = Decimal("1")
    effective_rate = full_rate * halving
    base = Decimal(str(vat_payable_l1 or 0))
    total = (base * effective_rate).quantize(Q2, rounding=ROUND_HALF_UP)
    breakdown = {
        "城市建设维护税": (base * facts.urban_construction_tax_rate * halving).quantize(
            Q2, rounding=ROUND_HALF_UP),
        "教育费附加": (base * facts.education_surcharge_rate * halving).quantize(
            Q2, rounding=ROUND_HALF_UP),
        "地方教育附加": (base * facts.local_education_surcharge_rate * halving).quantize(
            Q2, rounding=ROUND_HALF_UP),
    }
    return total, breakdown


HALVED_REF_DATE = date(2026, 6, 30)          # 六税两费减半有效窗口内
EXPIRED_REF_DATE = date(2028, 3, 31)         # 减半政策已到期 → halving_factor 为 None
TIERS = ["city", "county", "other"]
BASE_GRID = [Decimal("0"), Decimal("0.01"), Decimal("1000"), Decimal("12345.67"),
             Decimal("999999.99"), Decimal("1000000")]


class TestSurchargeFormulaPool:
    """必修二对拍：展示层两份乘法副本 → policy.effective_rates + price.tax_from_rate。"""

    @pytest.mark.parametrize("tier", TIERS)
    @pytest.mark.parametrize("halved", [True, False])
    @pytest.mark.parametrize("vat_payable", BASE_GRID)
    def test_pool_matches_legacy_amounts(self, vat_payable, tier, halved):
        legacy_total, legacy_items = _legacy_surcharge(
            float(vat_payable), halved, tier, ref_date=HALVED_REF_DATE)
        module = build_module_surcharge(float(vat_payable), halved, tier,
                                        ref_date=HALVED_REF_DATE)
        assert Decimal(str(module["total"])) == legacy_total
        for row in module["breakdown"]:
            assert Decimal(str(row["amount"])) == legacy_items[row["name"]]

    @pytest.mark.parametrize("tier", TIERS)
    def test_nominal_rate_text_unchanged(self, tier):
        """档位法定税率文案仍按名义税率显示，减半只进金额，不改口径文案。"""
        module = build_module_surcharge(100000.0, True, tier, ref_date=HALVED_REF_DATE)
        legacy_total, _items = _legacy_surcharge(100000.0, True, tier, ref_date=HALVED_REF_DATE)
        facts = load_surcharge_facts(ref_date=HALVED_REF_DATE, urban_tier=tier)
        assert module["full_rate"] == f"{float(facts.total_rate) * 100:.0f}%"
        assert Decimal(str(module["total"])) == legacy_total

    def test_expired_halving_raises_same_error_both_paths(self):
        """减半因子失效：两侧都必须显式报错，不静默按全额征后自称减半。"""
        with pytest.raises(PolicyExpiredError) as legacy_exc:
            _legacy_surcharge(1_000_000.0, True, "city", ref_date=EXPIRED_REF_DATE)
        with pytest.raises(PolicyExpiredError) as pool_exc:
            build_module_surcharge(1_000_000.0, True, "city", ref_date=EXPIRED_REF_DATE)
        assert str(pool_exc.value) == str(legacy_exc.value)


def _legacy_without_tax(amount_with_tax, tax_amount):
    """改造前 routers/invoices.py 的手写形态：quantize 未指定 rounding（默认 HALF_EVEN）。"""
    return (_d(amount_with_tax) - _d(tax_amount)).quantize(Q2)


TWO_DP_PAIRS = [
    (Decimal("100.00"), Decimal("13.00")),
    (Decimal("100.00"), Decimal("0")),
    (Decimal("999999.99"), Decimal("1234.56")),
    (Decimal("0.01"), Decimal("0.02")),
    (Decimal("113.00"), Decimal("13.00")),
    (Decimal("50.005"), Decimal("0.005")),
]


class TestDisplaySubtractionSwitch:
    """展示层减法收编对拍：手写 `(a-b).quantize(Q2)` → price.minus / without_tax_from。"""

    @pytest.mark.parametrize("gross,tax", TWO_DP_PAIRS)
    def test_pool_matches_legacy_on_cent_exact_inputs(self, gross, tax):
        """两侧都是分级金额时逐分相等——收编不改数值。"""
        assert without_tax_from(gross, tax) == _legacy_without_tax(gross, tax)
        assert minus(gross, tax) == _legacy_without_tax(gross, tax)

    def test_half_cent_boundary_aligns_with_command_layer(self):
        """半分界值：路由旧写法走 HALF_EVEN，池按全系统口径 HALF_UP。

        命令层 without_tax_from 一直是 HALF_UP（commands/orders/_invoice.py、
        intake_commands.py），路由自带副本才是两套口径的那一处；收编后两侧同源。
        """
        gross, tax = Decimal("100.005"), Decimal("0")
        assert _legacy_without_tax(gross, tax) == Decimal("100.00")
        assert without_tax_from(gross, tax) == Decimal("100.01")

    @pytest.mark.parametrize("left,right", TWO_DP_PAIRS)
    def test_str_from_float_inputs_match_legacy(self, left, right):
        """Form 参数是字符串：_d 折算路径与改造前显式 _d() 形态同值。"""
        assert minus(str(left), str(right)) == _legacy_without_tax(left, right)


class TestSumQuantizePoolSwitch:
    """列表合计的精度处理走池（X3 档）：改前默认 HALF_EVEN，改后池内 HALF_UP。

    合计是对 Numeric(12,2) 已落库金额列的 SQL SUM，结果必为分级值——
    分级值不存在半分界，两种舍入模式逐位同值；只有 3 位以上金额才会分道，
    那种值进不了这条取数路径（正对照见 test_half_cent_modes_differ）。
    """

    @pytest.mark.parametrize("parts", [
        [Decimal("100.00"), Decimal("13.00")],
        [Decimal("0.01")] * 7,
        [Decimal("999999.99"), Decimal("0.01")],
        [Decimal("20.01"), Decimal("20.01"), Decimal("20.01")],
        [Decimal("0")],
        [Decimal("-113.00"), Decimal("113.00")],
    ])
    def test_pool_and_default_mode_agree_on_cent_sums(self, parts):
        summed = sum(parts, Decimal("0"))
        assert quantize(summed) == summed.quantize(Q2)          # 改后：池内 HALF_UP
        assert quantize(summed) == summed.quantize(Q2, rounding=ROUND_HALF_EVEN)

    def test_float_noise_shape_still_agrees(self):
        """REAL 回读带二进制噪声时，两种模式仍同值（噪声远小于半分界）。"""
        noisy = Decimal(str(0.1 + 0.2))                         # 0.30000000000000004
        assert noisy != Decimal("0.30")                          # 噪声确实存在
        assert quantize(noisy) == Decimal("0.30") == noisy.quantize(Q2)

    def test_half_cent_modes_differ(self):
        """正对照：3 位金额的半分界值上两种模式才会分道，证明上面的「同值」不是空断言。"""
        half_cent = Decimal("100.125")
        assert half_cent.quantize(Q2) == Decimal("100.12")                   # 默认 HALF_EVEN
        assert quantize(half_cent) == Decimal("100.13")                      # 池内 HALF_UP
