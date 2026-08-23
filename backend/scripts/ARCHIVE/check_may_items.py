import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()
c.execute('''
    SELECT id, item_type, amount, direction, resolved, action, notes
    FROM reconciliation_items
    WHERE reconciliation_id = 5
''')
print("2026-05对账未达项:")
for row in c.fetchall():
    print(row)
conn.close()
