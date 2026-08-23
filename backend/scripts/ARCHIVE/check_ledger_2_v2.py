"""精确诊断账本2"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timedelta
from decimal import Decimal
from database import SessionLocal
import models as m
from utils import _d, Q2, end_of_day
from models_finance import Ledger
from crud.finance._snapshot import LedgerSnapshot
from crud.finance._profit import compute_cumulative_profit
from crud.finance.opening_balances import get_latest_opening_balance

db = SessionLocal()
aid = 2
now = datetime.now()
query_end = end_of_day(now)

# ── BS 的 Snapshot ──
sn = LedgerSnapshot(db, aid, bs_cutoff=query_end)

# ── 1. 库存 ──
print("=== 库存 ===")
all_moves = db.query(m.StockMove).filter(m.StockMove.account_id == aid).all()
print(f"总 StockMove 条数: {len(all_moves)}")
for sm in all_moves:
    print(f"  id={sm.id} pid={sm.product_id} qty={sm.quantity_l1} cost={sm.total_cost_l2} move_date={sm.move_date_l1} source={sm.source_type}:{sm.source_id}")

as_of = sn.stock_moves()
print(f"\nBS cutoff ({query_end}) 过滤后: {len(as_of)} 条")

inv_agg = {}
for m in as_of:
    pid = m.product_id
    if pid not in inv_agg:
        inv_agg[pid] = {"qty": Decimal("0"), "value": Decimal("0")}
    qty = Decimal(str(m.quantity_l1))
    cost = _d(m.total_cost_l2)
    vd = abs(cost) * (Decimal("1") if qty > 0 else Decimal("-1"))
    inv_agg[pid]["qty"] += qty
    inv_agg[pid]["value"] += vd

inv_value = Decimal("0")
for pid, agg in inv_agg.items():
    sign = "+" if agg["qty"] > 0 else "-"
    print(f"  product {pid}: qty={agg['qty']} value={agg['value']} {sign}")
    if agg["qty"] > 0:
        inv_value += agg["value"]
print(f"BS inventory_value = {inv_value}")

# ── 2. 货币资金 ──
print("\n=== 货币资金 ===")
print(f"sn.bal(1001) = {sn.bal('1001')}")
print(f"sn.bal(1002) = {sn.bal('1002')}")
print(f"sn._ledger exists: {sn._ledger is not None}")

# ── 3. 逐项验证 BS 汇总 ──
print("\n=== BS 各项 ===")
end_cash = sn.bal("1001")
end_bank = sn.bal("1002")
ar = sn.bal("1122")
prep = sn.bal("1123")
prep_tax = Decimal("0")  # depends on VAT net
fa = sn.bal("1601")
ad = sn.crd("1602")
ia = sn.bal("1701")
aa = sn.crd("1702")
def1901 = sn.bal("1901")
other_recv = sn.bal("1221")

# VAT
vat_cr = sn.crd("222101") + sn.crd("222107") + sn.crd("222103")
vat_dr = sn.bal("222102") + sn.bal("222106")
vat_net = vat_cr - vat_dr
prepaid_tax_actual = (-vat_net) if vat_net < 0 else Decimal("0")

print(f"ending_cash(1001) = {end_cash}")
print(f"ending_bank(1002) = {end_bank}")
print(f"AR(1122) = {ar}")
print(f"prep(1123) = {prep}")
print(f"other_recv(1221) = {other_recv}")  # MISSING!
print(f"FA(1601) = {fa}")
print(f"acc_depr(1602) = {ad}")
print(f"IA(1701) = {ia}")
print(f"acc_amort(1702) = {aa}")
print(f"def1901 = {def1901}")
print(f"inventory = {inv_value}")
print(f"prepaid_tax = {prepaid_tax_actual}")

# current assets in CRUD BS
curr_bs = end_cash + end_bank + ar + prep + inv_value + prepaid_tax_actual + def1901
print(f"\nCRUD BS total_current_assets = {curr_bs}")

# actual current assets should include other_receivable
curr_actual = end_cash + end_bank + ar + prep + inv_value + prepaid_tax_actual + other_recv + def1901
print(f"Actual total_current_assets = {curr_actual}")
print(f"Missing from BS: {curr_actual - curr_bs}")

nca = fa - ad + ia - aa
print(f"total_non_current_assets = {nca}")
print(f"total_assets (CRUD BS) = {curr_bs + nca}")
print(f"total_assets (actual) = {curr_actual + nca}")

# ── 4. period_profit ──
print("\n=== period_profit ===")
ob = sn.opening_balance
op_open = datetime.combine(ob.date_l1, datetime.min.time()) if ob else datetime(2000,1,1)
op_end = query_end

# 用 pnl_dc (当前方式)
pft_before = compute_cumulative_profit(sn, op_open, op_end)
it_d, it_c = sn.pnl_dc("6801", op_open, op_end)
it_expense = (it_d - it_c).quantize(Q2)
pp_pnl = (pft_before - it_expense).quantize(Q2)
print(f"period_profit (pnl_dc, 不含period_close) = {pp_pnl}")

# 用 per_dc (含period_close) — 模拟 DSL bucket=ALL
# compute with per_dc
revenue_all = Decimal("0")
for code in ["6001", "6051"]:
    d, c = sn.per_dc(code, op_open, op_end)
    revenue_all += c - d

cogs_all = Decimal("0")
for code in ["6401"]:
    d, c = sn.per_dc(code, op_open, op_end)
    cogs_all += d - c

expenses_all = Decimal("0")
from crud.finance._profit import EXPENSE_CODES, SURCHARGE_SUB_CODES, NON_OP_INCOME_CODES, NON_OP_EXPENSE_CODES
for code in EXPENSE_CODES:
    d, c = sn.per_dc(code, op_open, op_end)
    net = d - c
    if code == "6403" and net == Decimal("0"):
        for sc in SURCHARGE_SUB_CODES:
            sd, sc_v = sn.per_dc(sc, op_open, op_end)
            net += sd - sc_v
    expenses_all += net

non_op_income_all = Decimal("0")
for code in NON_OP_INCOME_CODES:
    d, c = sn.per_dc(code, op_open, op_end)
    non_op_income_all += c - d

non_op_expense_all = Decimal("0")
for code in NON_OP_EXPENSE_CODES:
    d, c = sn.per_dc(code, op_open, op_end)
    non_op_expense_all += d - c

profit_before_tax_all = (revenue_all - cogs_all - expenses_all + non_op_income_all - non_op_expense_all).quantize(Q2)
it_d_all, it_c_all = sn.per_dc("6801", op_open, op_end)
it_expense_all = (it_d_all - it_c_all).quantize(Q2)
pp_all = (profit_before_tax_all - it_expense_all).quantize(Q2)

print(f"period_profit (per_dc, 含period_close) = {pp_all}")

# ── 5. equity 汇总 ──
print("\n=== 权益 ===")
paid_in = sn.crd("3001").quantize(Q2)
cyp = sn.crd("4103").quantize(Q2)
rep = sn.crd("4104").quantize(Q2)
opening_re = _d(ob.retained_earnings_l1) if ob else Decimal("0")

retained = (opening_re + cyp + rep).quantize(Q2)
print(f"paid_in_capital = {paid_in}")
print(f"current_year_profit(4103) = {cyp}")
print(f"retained_earnings_prev(4104) = {rep}")
print(f"opening_retained_earnings = {opening_re}")
print(f"retained_earnings = {retained}")

# CRUD BS current total_equity
eq_crud = paid_in + retained + pp_pnl
print(f"\ntotal_equity (CRUD BS, pnl_dc period_profit) = {eq_crud}")

# Fixed total_equity using ALL-inclusive period_profit  
eq_fixed = paid_in + retained + pp_all
print(f"total_equity (fixed, per_dc period_profit) = {eq_fixed}")

# ── 6. 汇总对比 ──
print("\n=== 最终对比 ===")
L = sn.crd("2202").quantize(Q2) + sn.crd("2211").quantize(Q2) + sn.crd("2241").quantize(Q2) + sn.crd("2501").quantize(Q2)
# VAT/surcharge/income_tax
vat_pay = max(vat_net, Decimal("0"))
surch = sn.crd("222104") + sn.crd("222110") + sn.crd("222111") + sn.crd("222112")
for c in ["222113","222114","222115","222116","222117","222118","222119","222120"]:
    surch += sn.crd(c)
inc_tax = max(sn.crd("222105"), Decimal("0"))
pit = sn.crd("222108")
tax_total = vat_pay + surch + inc_tax + pit
L_total = sn.crd("2202").quantize(Q2) + sn.crd("2211").quantize(Q2) + tax_total + sn.crd("2241").quantize(Q2) + sn.crd("2501").quantize(Q2)

print(f"负债合计 = {L_total}")
print(f"资产合计(CRUD) = {curr_bs + nca}")
print(f"资产合计(实际含other_recv+inventory) = {curr_actual + nca}")
print(f"权益合计(CRUD) = {eq_crud}")
print(f"权益合计(修复后) = {eq_fixed}")
print(f"diff(CRUD) = {(curr_bs + nca) - (L_total + eq_crud)}")
print(f"diff(仅修period_profit, 不含asset修复) = {(curr_bs + nca) - (L_total + eq_fixed)}")
print(f"diff(全修复) = {(curr_actual + nca) - (L_total + eq_fixed)}")

db.close()
