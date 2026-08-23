import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== account_moves 表结构 ===")
c.execute('PRAGMA table_info(account_moves)')
for row in c.fetchall():
    print(row)

conn.close()
