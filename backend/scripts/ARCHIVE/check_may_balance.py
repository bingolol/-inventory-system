import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 2026-05-31 之前的银行账户凭证 ===")
c.execute('''
    SELECT am.id, am.date, aml.debit, aml.credit
    FROM account_moves am
    JOIN account_move_lines aml ON am.id = aml.move_id
    WHERE aml.ledger_account_id = 83 AND am.ledger_id = 3 AND am.date <= '2026-05-31'
    ORDER BY am.date
''')
total_debit = 0
total_credit = 0
for row in c.fetchall():
    print(row)
    total_debit += row[2] or 0
    total_credit += row[3] or 0

print(f"\n总收入: {total_debit}")
print(f"总支出: {total_credit}")
print(f"余额: {total_debit - total_credit}")

conn.close()
