import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 所有银行交易 ===")
c.execute('''
    SELECT id, transaction_date, amount, transaction_type, description
    FROM bank_transactions
    WHERE bank_account_id = 2
    ORDER BY transaction_date
''')
for row in c.fetchall():
    print(row)

print("\n=== 所有银行存款凭证 ===")
c.execute('''
    SELECT m.id, m.move_type, m.date, ml.debit, ml.credit 
    FROM account_moves m 
    JOIN account_move_lines ml ON m.id = ml.move_id 
    JOIN ledger_accounts la ON ml.ledger_account_id = la.id 
    WHERE la.code = '1002' AND m.ledger_id = 3
    ORDER BY m.date
''')
total_debit = 0
total_credit = 0
for row in c.fetchall():
    print(row)
    total_debit += row[3]
    total_credit += row[4]
print(f"借方合计: {total_debit}, 贷方合计: {total_credit}, 余额: {total_debit - total_credit}")

conn.close()
