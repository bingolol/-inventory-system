import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 所有调节表明细（reconciliation_id=10） ===")
c.execute('''
    SELECT id, reconciliation_id, item_type, amount, direction, notes, resolved, source_ids, source_dates
    FROM reconciliation_items
    WHERE reconciliation_id = 10
''')
for row in c.fetchall():
    print(row)

conn.close()
