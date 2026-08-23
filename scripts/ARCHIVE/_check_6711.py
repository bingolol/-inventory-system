"""检查 6711 滞纳金是否被 period_close 结转"""
import sqlite3
from decimal import Decimal

DB_PATH = r"c:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"
conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

# 查 6711 所有分录
print("=== 6711 营业外支出 全部分录 ===")
cur.execute("""
    SELECT aml.id, am.name, am.date_l1, am.source_model, am.source_id,
           aml.debit_l2, aml.credit_l2, am.is_reversal
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE la.code LIKE '6711%'
    ORDER BY am.date_l1, aml.id
""")
total_d = Decimal("0")
total_c = Decimal("0")
for row in cur.fetchall():
    aml_id, move_name, date_l1, sm, si, d, c, is_rev = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    total_d += d
    total_c += c
    rev = "[冲红]" if is_rev else ""
    print(f"  aml={aml_id} {move_name} {date_l1} {sm}#{si} {rev} 借{d} 贷{c}")
print(f"\n  合计: 借{total_d}, 贷{total_c}, 净额(借-贷){total_d-total_c}")

# 查 2026-06 period_close 凭证是否包含 6711
print("\n=== 2026-06 period_close 凭证 ===")
cur.execute("""
    SELECT aml.id, la.code, la.name, aml.debit_l2, aml.credit_l2
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE am.source_model = 'period_close' AND am.date_l1 = '2026-06-30'
    ORDER BY la.code
""")
for row in cur.fetchall():
    aml_id, code, name, d, c = row
    print(f"  {code} {name}: 借{d} 贷{c}")

# 检查 period_close 应该结转哪些科目
print("\n=== 2026-06 末 P&L 科目余额（应全部为0，非0的表示未结转）===")
cur.execute("""
    SELECT la.code, la.name,
           SUM(aml.debit_l2) as total_d, SUM(aml.credit_l2) as total_c
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE (la.code LIKE '6%' OR la.code LIKE '5%')
      AND am.date_l1 <= '2026-06-30'
      AND am.is_reversal = 0
    GROUP BY la.code, la.name
    HAVING ABS(SUM(aml.debit_l2) - SUM(aml.credit_l2)) > 0.001
    ORDER BY la.code
""")
for row in cur.fetchall():
    code, name, d, c = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    print(f"  {code} {name}: 借{d} 贷{c} 净额{d-c}")

conn.close()
