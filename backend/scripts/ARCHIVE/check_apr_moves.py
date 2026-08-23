import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()
c.execute('''
    SELECT m.id, m.move_type, m.date, ml.debit, ml.credit 
    FROM account_moves m 
    JOIN account_move_lines ml ON m.id = ml.move_id 
    JOIN ledger_accounts la ON ml.ledger_account_id = la.id 
    WHERE la.code = '1002' AND m.ledger_id = 3 AND m.date <= '2026-04-30'
    ORDER BY m.date
''')
print("2026-04月末前的银行存款凭证:")
total_debit = 0
total_credit = 0
for row in c.fetchall():
    print(row)
    total_debit += row[3]
    total_credit += row[4]
print(f"借方合计: {total_debit}, 贷方合计: {total_credit}, 余额: {total_debit - total_credit}")
conn.close()
