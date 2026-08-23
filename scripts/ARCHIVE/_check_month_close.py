"""检查月结后 222105 和 BS 关键数据"""
import sqlite3
from decimal import Decimal

DB_PATH = r"c:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"
conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

# 查 222105 所有分录
print("=== 222105 应交所得税 全部分录 ===")
cur.execute("""
    SELECT aml.id, am.name, am.date_l1, am.source_model, am.source_id,
           aml.debit_l2, aml.credit_l2, am.is_reversal
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE la.code = '222105'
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
print(f"\n  合计: 借方 {total_d}, 贷方 {total_c}, 净额(贷-借) {total_c - total_d}")

# 查 6601 管理费用所有分录（6月）
print("\n=== 6601 管理费用 2026-06 分录 ===")
cur.execute("""
    SELECT aml.id, am.name, am.date_l1, am.source_model, am.source_id,
           aml.debit_l2, aml.credit_l2
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE la.code = '6601' AND am.date_l1 LIKE '2026-06%'
    ORDER BY am.date_l1, aml.id
""")
total_d = Decimal("0")
total_c = Decimal("0")
for row in cur.fetchall():
    aml_id, move_name, date_l1, sm, si, d, c = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    total_d += d
    total_c += c
    print(f"  aml={aml_id} {move_name} {date_l1} {sm}#{si} 借{d} 贷{c}")
print(f"\n  合计: 借方 {total_d}, 贷方 {total_c}")

# 查 4103 本年利润
print("\n=== 4103 本年利润 全部分录 ===")
cur.execute("""
    SELECT aml.id, am.name, am.date_l1, am.source_model, am.source_id,
           aml.debit_l2, aml.credit_l2
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE la.code = '4103'
    ORDER BY am.date_l1, aml.id
""")
total_d = Decimal("0")
total_c = Decimal("0")
for row in cur.fetchall():
    aml_id, move_name, date_l1, sm, si, d, c = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    total_d += d
    total_c += c
    print(f"  aml={aml_id} {move_name} {date_l1} {sm}#{si} 借{d} 贷{c}")
print(f"\n  合计: 借方 {total_d}, 贷方 {total_c}, 净额(贷-借) {total_c - total_d}")

# 查 6801 所得税费用
print("\n=== 6801 所得税费用 全部分录 ===")
cur.execute("""
    SELECT aml.id, am.name, am.date_l1, am.source_model, am.source_id,
           aml.debit_l2, aml.credit_l2
    FROM account_move_lines aml
    JOIN account_moves am ON aml.move_id = am.id
    JOIN ledger_accounts la ON aml.ledger_account_id = la.id
    WHERE la.code LIKE '6801%'
    ORDER BY am.date_l1, aml.id
""")
total_d = Decimal("0")
total_c = Decimal("0")
for row in cur.fetchall():
    aml_id, move_name, date_l1, sm, si, d, c = row
    d = Decimal(str(d or 0))
    c = Decimal(str(c or 0))
    total_d += d
    total_c += c
    print(f"  aml={aml_id} {move_name} {date_l1} {sm}#{si} 借{d} 贷{c}")
print(f"\n  合计: 借方 {total_d}, 贷方 {total_c}, 净额(借-贷) {total_d - total_c}")

conn.close()
