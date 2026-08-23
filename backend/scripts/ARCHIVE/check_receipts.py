import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()
c.execute('''
    SELECT id, receipt_date, amount, receipt_type, related_entity_id
    FROM receipts
    WHERE account_id = 3
    ORDER BY receipt_date
''')
print("所有收款:")
for row in c.fetchall():
    print(row)
conn.close()
