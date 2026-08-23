"""详细检查 Q2 period_close 凭证"""
import sqlite3
from decimal import Decimal

DB_PATH = r"c:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"
conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

# 查 2026-06 period_close 凭证全部行
print("=== GEN-2026-0066 period_close 凭证全部分录 ===")
cur.execute("""
    SELECT aml.id, la.code, la.name, aml.debit_l2, aml.credit_l2, am.date_l1
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE am.name = 'GEN-2026-0066'
    ORDER BY la.code
""")
total_d = Decimal("0")
total_c = Decimal("0")
for row in cur.fetchall():
    aml_id, code, name, d, c, date = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    total_d += d
    total_c += c
    print(f"  {code} {name}: 借{d} 贷{c}")
print(f"\n  合计: 借{total_d} 贷{total_c}")

# 查 2026-06 末所有 P&L 科目余额（应全部被结转为0）
print("\n=== 2026-06-30 P&L 科目余额（应全为0）===")
cur.execute("""
    SELECT la.code, la.name,
           SUM(aml.debit_l2) as total_d, SUM(aml.credit_l2) as total_c
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE la.code LIKE '6%' AND am.date_l1 <= '2026-06-30'
    GROUP BY la.code, la.name
    HAVING SUM(aml.debit_l2) != SUM(aml.credit_l2)
    ORDER BY la.code
""")
for row in cur.fetchall():
    code, name, d, c = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    print(f"  {code} {name}: 借{d} 贷{c} 净额(借-贷){d-c}")

# 查 BS 关键数据
print("\n=== BS 关键数据 ===")
cur.execute("""
    SELECT la.code, la.name,
           SUM(aml.debit_l2) as total_d, SUM(aml.credit_l2) as total_c
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE la.code IN ('1002','1122','1221','1601','1602','2202','2210','222101','222103','222105','222110','2241','4103','4104')
      AND am.date_l1 <= '2026-06-30'
      AND am.is_reversal = 0
    GROUP BY la.code, la.name
    ORDER BY la.code
""")
for row in cur.fetchall():
    code, name, d, c = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    print(f"  {code} {name}: 借{d} 贷{c} 净额(借-贷){d-c}")

conn.close()
