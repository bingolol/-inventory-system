import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 2025-12 对账未达项 ===")
c.execute('''
    SELECT id, item_type, amount, direction, resolved, action, notes
    FROM reconciliation_items
    WHERE reconciliation_id = 9
''')
for row in c.fetchall():
    print(row)

print("\n=== 2026-05 对账未达项 ===")
c.execute('''
    SELECT id, item_type, amount, direction, resolved, action, notes
    FROM reconciliation_items
    WHERE reconciliation_id = 5
''')
for row in c.fetchall():
    print(row)

print("\n=== 所有对账状态 ===")
c.execute('''
    SELECT id, period, status, book_balance, statement_balance, balanced
    FROM bank_reconciliations
    WHERE account_id = 3
    ORDER BY period
''')
for row in c.fetchall():
    print(row)

conn.close()
