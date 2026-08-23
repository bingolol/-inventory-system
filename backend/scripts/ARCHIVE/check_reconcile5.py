import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 2026-05 调节表 ===")
c.execute('''
    SELECT id, period, book_balance, statement_balance, adjusted_book, adjusted_statement, balanced, status
    FROM bank_reconciliations
    WHERE id = 5
''')
print(c.fetchall())

print("\n=== 2026-05 调节表明细 ===")
c.execute('''
    SELECT id, item_type, amount, direction, notes, resolved
    FROM reconciliation_items
    WHERE reconciliation_id = 5
''')
for row in c.fetchall():
    print(row)

conn.close()
