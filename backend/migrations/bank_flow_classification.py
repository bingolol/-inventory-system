"""bank_transaction_classifications 表：银行流水的现金流分类认领（幂等）。

为什么单独一张表而不是给 `bank_transactions` 加一列：流水表是账务事实真相源，
有不可变触发器保护；「归现金流量表哪一行」是人工判断，需要能改、需要留审计
轨迹（依据/认领人/时间）。判断放独立表，事实表的完全不可变不被破坏。

同一笔流水同时只能有一条有效认领（`is_active=1`）——改判或撤销时旧行置
`is_active=0` 留痕，不删。这个约束用部分唯一索引保证，不靠应用层自觉。
"""


def run(engine):
    from sqlalchemy import text
    with engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS bank_transaction_classifications ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  account_id INTEGER NOT NULL REFERENCES accounts(id),"
            "  bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),"
            "  cash_flow_item_code_l1 VARCHAR(10) NOT NULL,"
            "  basis_l1 VARCHAR(500) NOT NULL,"
            "  operator VARCHAR(50) NOT NULL,"
            "  is_active BOOLEAN NOT NULL,"
            "  revoked_at DATETIME,"
            "  revoked_reason VARCHAR(500),"
            "  created_at DATETIME NOT NULL"
            ")"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_btc_account_id "
            "ON bank_transaction_classifications (account_id)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_btc_bank_transaction_id "
            "ON bank_transaction_classifications (bank_transaction_id)"
        ))
        # 同一笔流水至多一条有效认领：改判留痕而不是叠出两条
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_btc_active_per_transaction "
            "ON bank_transaction_classifications (bank_transaction_id) "
            "WHERE is_active = 1"
        ))
        conn.commit()
