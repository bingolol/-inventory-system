import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()
c.execute('''
    SELECT m.id, m.move_type, m.date, m.source_model, m.source_id
    FROM account_moves m 
    WHERE m.ledger_id = 3 AND m.date <= '2025-12-31'
    ORDER BY m.date
''')
print("2025-12月末前的所有凭证:")
for row in c.fetchall():
    print(row)
conn.close()
