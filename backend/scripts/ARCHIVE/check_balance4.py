import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 所有会计凭证行（ledger_id=3） ===")
c.execute('''
    SELECT am.id, am.date, aml.ledger_account_id, aml.debit, aml.credit, aml.name
    FROM account_moves am
    JOIN account_move_lines aml ON am.id = aml.move_id
    WHERE am.ledger_id = 3
    ORDER BY am.date
''')
for row in c.fetchall():
    print(row)

conn.close()
