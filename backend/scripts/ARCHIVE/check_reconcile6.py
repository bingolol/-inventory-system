import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 对账记录 id=5 ===")
c.execute('''
    SELECT id, period, book_balance, statement_balance, adjusted_book, adjusted_statement, balanced, status, created_at, updated_at
    FROM bank_reconciliations
    WHERE id = 5
''')
for row in c.fetchall():
    print(row)

conn.close()
