import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 2025-12 调节表 ===")
c.execute('''
    SELECT id, period, book_balance, statement_balance, adjusted_book, adjusted_statement, balanced, status
    FROM bank_reconciliations
    WHERE id = 10
''')
print(c.fetchall())

print("\n=== 2025-12 调节表明细 ===")
c.execute('''
    SELECT id, item_type, amount, direction, notes, resolved
    FROM reconciliation_items
    WHERE reconciliation_id = 10
''')
for row in c.fetchall():
    print(row)

conn.close()
