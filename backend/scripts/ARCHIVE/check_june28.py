import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 2026-06-28 的凭证 ===")
c.execute('''
    SELECT am.id, am.date, am.move_type, am.name, aml.ledger_account_id, aml.debit, aml.credit
    FROM account_moves am
    JOIN account_move_lines aml ON am.id = aml.move_id
    WHERE am.date = '2026-06-28' AND am.ledger_id = 3
''')
for row in c.fetchall():
    print(row)

conn.close()
