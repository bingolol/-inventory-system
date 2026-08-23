import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()
c.execute('''
    SELECT id, period, status, book_balance, statement_balance, balanced
    FROM bank_reconciliations
    WHERE account_id = 3
    ORDER BY period
''')
print("所有对账状态:")
for row in c.fetchall():
    print(row)
conn.close()
