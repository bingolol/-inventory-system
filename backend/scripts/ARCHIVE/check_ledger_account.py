import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== LedgerAccount code='1002' ===")
c.execute('''
    SELECT id, ledger_id, code, name
    FROM ledger_accounts
    WHERE code = '1002'
''')
for row in c.fetchall():
    print(row)

conn.close()
