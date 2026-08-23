import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()
c.execute('''
    SELECT m.id, m.ledger_id, m.move_type, m.date, ml.debit, ml.credit 
    FROM account_moves m 
    JOIN account_move_lines ml ON m.id = ml.move_id 
    JOIN ledger_accounts la ON ml.ledger_account_id = la.id 
    WHERE la.code = '1002' AND m.date <= '2025-12-31' 
    ORDER BY m.date
''')
for row in c.fetchall():
    print(row)
conn.close()
