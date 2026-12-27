"""真相源流水表 SQLite 触发器（数据库级防护：不可变 + 行级约束）"""
import sqlalchemy

from posted_document_guards import posted_document_triggers


# 早期版本可能残留的命名变体，重建时一并清除，保证幂等
_LEGACY_TRIGGER_NAMES = [
    "trg_immutable_fixed_asset_depreciations",
    "trg_immutable_intangible_asset_amortizations",
]


def run(engine):
    triggers = _immutable_update_triggers()
    triggers += _immutable_delete_triggers()
    triggers += _row_constraint_triggers()
    triggers.extend(posted_document_triggers())

    with engine.connect() as conn:
        # SQLite 不为 DDL 自动起事务。整组约束一次替换，安装失败仍保留原保护。
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        for legacy in _LEGACY_TRIGGER_NAMES:
            conn.execute(sqlalchemy.text(f"DROP TRIGGER IF EXISTS {legacy}"))
        for trg_name, sql in triggers:
            conn.execute(sqlalchemy.text(f"DROP TRIGGER IF EXISTS {trg_name}"))
            conn.execute(sqlalchemy.text(sql))
        conn.commit()
    print(f"[ImmutableTriggers] 已创建 {len(triggers)} 个触发器（不可变 UPDATE/DELETE + 行级约束）")


def _immutable_update_triggers():
    """真相源表禁止 UPDATE；错误更正走红冲。触发器名沿用既有硬编码名。

    分录行例外：核销推进（reconciled、amount_residual_l2）是生产流程的合法
    UPDATE（engine_receivable.py），触发器用 WHEN 只拦账务事实字段变化。
    """
    entries = [
        ("trg_immutable_stock_moves", "stock_moves",
         "StockMove 是库存真相源，禁止 UPDATE，错误更正请通过红冲调整单实现"),
        ("trg_immutable_account_moves", "account_moves",
         "AccountMove 是会计凭证真相源，禁止 UPDATE，错误更正请通过红字冲销实现",
         # WHEN 只拦账务事实字段：purchase_order_ref 是关联引用（#331），补齐缺失
         # 引用（NULL→非 NULL，存量回填）放行；已写入的引用被锁定，改动或清空仍拦。
         "NEW.ledger_id IS NOT OLD.ledger_id "
         "OR NEW.journal_id IS NOT OLD.journal_id "
         "OR NEW.name IS NOT OLD.name "
         "OR NEW.move_type IS NOT OLD.move_type "
         "OR NEW.date_l1 IS NOT OLD.date_l1 "
         "OR NEW.state IS NOT OLD.state "
         "OR NEW.ref IS NOT OLD.ref "
         "OR NEW.source_type IS NOT OLD.source_type "
         "OR NEW.source_id IS NOT OLD.source_id "
         "OR NEW.amount_total_l2 IS NOT OLD.amount_total_l2 "
         "OR NEW.amount_untaxed_l2 IS NOT OLD.amount_untaxed_l2 "
         "OR NEW.amount_tax_l2 IS NOT OLD.amount_tax_l2 "
         "OR NEW.operator_id IS NOT OLD.operator_id "
         "OR NEW.posted_at IS NOT OLD.posted_at "
         "OR NEW.reversed_entry_id IS NOT OLD.reversed_entry_id "
         "OR NEW.is_reversal IS NOT OLD.is_reversal "
         "OR (OLD.purchase_order_ref IS NOT NULL "
         "AND NEW.purchase_order_ref IS NOT OLD.purchase_order_ref)"),
        ("trg_immutable_depreciations", "fixed_asset_depreciations",
         "FixedAssetDepreciation 是折旧真相源，禁止 UPDATE"),
        ("trg_immutable_bank_transactions", "bank_transactions",
         "BankTransaction 是银行流水真相源，禁止修改账务事实，错误更正请通过红冲实现",
         "NEW.account_id IS NOT OLD.account_id "
         "OR NEW.bank_account_id IS NOT OLD.bank_account_id "
         "OR NEW.transaction_type IS NOT OLD.transaction_type "
         "OR NEW.amount_l1 IS NOT OLD.amount_l1 "
         "OR NEW.balance_after_l4 IS NOT OLD.balance_after_l4 "
         "OR NEW.transaction_date_l1 IS NOT OLD.transaction_date_l1 "
         "OR NEW.description IS NOT OLD.description "
         "OR NEW.reference_no IS NOT OLD.reference_no "
         "OR NEW.flow_category_l2 IS NOT OLD.flow_category_l2 "
         "OR NEW.cash_flow_item_code_l2 IS NOT OLD.cash_flow_item_code_l2 "
         "OR NEW.source_type IS NOT OLD.source_type "
         "OR NEW.source_id IS NOT OLD.source_id"),
        ("trg_immutable_amortizations", "intangible_asset_amortizations",
         "IntangibleAssetAmortization 是摊销流水真相源，禁止 UPDATE"),
        ("trg_immutable_account_move_lines", "account_move_lines",
         "分录行是借贷金额与往来对象真相源，禁止 UPDATE，错误更正请通过红字冲销实现",
         "NEW.debit_l2 IS NOT OLD.debit_l2 "
         "OR NEW.credit_l2 IS NOT OLD.credit_l2 "
         "OR NEW.amount_currency_l2 IS NOT OLD.amount_currency_l2 "
         "OR NEW.move_id IS NOT OLD.move_id "
         "OR NEW.ledger_account_id IS NOT OLD.ledger_account_id "
         "OR NEW.currency_id IS NOT OLD.currency_id "
         "OR NEW.name IS NOT OLD.name "
         "OR NEW.partner_id IS NOT OLD.partner_id "
         "OR NEW.partner_type IS NOT OLD.partner_type "
         "OR NEW.product_id IS NOT OLD.product_id "
         "OR NEW.display_type IS NOT OLD.display_type"),
    ]
    return [
        (trg_name, _immutable_update_trigger_sql(trg_name, table, msg, when))
        for trg_name, table, msg, *rest in entries
        for when in [rest[0] if rest else None]
    ]


def _immutable_delete_triggers():
    """真相源表禁止 DELETE，历史完整性保护。"""
    entries = [
        ("stock_moves", "StockMove 是库存真相源"),
        ("account_moves", "AccountMove 是会计凭证真相源"),
        ("fixed_asset_depreciations", "FixedAssetDepreciation 是折旧真相源"),
        ("bank_transactions", "BankTransaction 是银行流水真相源"),
        ("intangible_asset_amortizations", "IntangibleAssetAmortization 是摊销流水真相源"),
        ("account_move_lines", "分录行是借贷金额与往来对象真相源"),
    ]
    return [
        (f"trg_immutable_delete_{table}", _delete_trigger_sql(table, f"{desc}，禁止 DELETE，历史完整性保护"))
        for table, desc in entries
    ]


def _row_constraint_triggers():
    """行级约束（存储层防线矩阵 CHECK 项）：SQLite 不支持 ALTER TABLE ADD CHECK，
    以 BEFORE INSERT/UPDATE 触发器 + RAISE(ABORT) 落地，语义等价于 CHECK。
    WHERE 条件对 NULL 天然放行（NULL 比较结果非真）。

    触发器名与建表 SQL 由同一条 (表, 事件, 规则) 生成：两处各写一遍会让声明名与
    实际安装名分叉，按声明名核对防线的判据就会误判。
    """
    return [
        (f"trg_check_{table}_{event}", _row_constraint_sql(table, event, rules))
        for table, event, rules in _ROW_CONSTRAINTS
    ]


# (表, 事件, [(中止消息, WHERE 条件)])：一行对应一个触发器
_ROW_CONSTRAINTS = [
    ("account_move_lines", "INSERT", [
        ("分录行借贷互斥：同一行 debit_l2 与 credit_l2 不得同时非零",
         "NEW.debit_l2 != 0 AND NEW.credit_l2 != 0"),
        ("分录行借贷金额非负：debit_l2 与 credit_l2 不得为负",
         "NEW.debit_l2 < 0 OR NEW.credit_l2 < 0"),
    ]),
    ("account_move_lines", "UPDATE", [
        ("分录行借贷互斥：同一行 debit_l2 与 credit_l2 不得同时非零",
         "NEW.debit_l2 != 0 AND NEW.credit_l2 != 0"),
        ("分录行借贷金额非负：debit_l2 与 credit_l2 不得为负",
         "NEW.debit_l2 < 0 OR NEW.credit_l2 < 0"),
    ]),
    ("inventory", "INSERT", [
        ("库存行非负：quantity_l4 与 average_cost_l4 不得为负",
         "NEW.quantity_l4 < 0 OR NEW.average_cost_l4 < 0"),
    ]),
    ("inventory", "UPDATE", [
        ("库存行非负：quantity_l4 与 average_cost_l4 不得为负",
         "NEW.quantity_l4 < 0 OR NEW.average_cost_l4 < 0"),
    ]),
    ("payments", "INSERT", [
        ("付款金额不得为 0：正数为付款、负数为红冲，0 不是有效付款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("payments", "UPDATE", [
        ("付款金额不得为 0：正数为付款、负数为红冲，0 不是有效付款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("receipts", "INSERT", [
        ("收款金额不得为 0：正数为收款、负数为红冲，0 不是有效收款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("receipts", "UPDATE", [
        ("收款金额不得为 0：正数为收款、负数为红冲，0 不是有效收款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("personal_advance_repayments", "INSERT", [
        ("偿还金额必须大于 0：0 不是有效偿还事实",
         "NEW.amount_l1 <= 0"),
        ("待分配偿还必须关联已有银行流水：advance_id 为空时 bank_transaction_id 不得为空",
         "NEW.advance_id IS NULL AND NEW.bank_transaction_id IS NULL"),
    ]),
    ("personal_advance_repayments", "UPDATE", [
        ("偿还金额必须大于 0：0 不是有效偿还事实",
         "NEW.amount_l1 <= 0"),
        ("待分配偿还必须关联已有银行流水：advance_id 为空时 bank_transaction_id 不得为空",
         "NEW.advance_id IS NULL AND NEW.bank_transaction_id IS NULL"),
    ]),
]


def _immutable_update_trigger_sql(trg_name, table, msg, when=None):
    when_clause = f"WHEN {when} " if when else ""
    return (
        f"CREATE TRIGGER {trg_name} "
        f"BEFORE UPDATE ON {table} "
        f"{when_clause}"
        f"BEGIN "
        f"SELECT RAISE(ABORT, '{msg}'); "
        f"END"
    )


def _delete_trigger_sql(table, msg):
    return (
        f"CREATE TRIGGER trg_immutable_delete_{table} "
        f"BEFORE DELETE ON {table} "
        f"BEGIN "
        f"SELECT RAISE(ABORT, '{msg}'); "
        f"END"
    )


def _row_constraint_sql(table, event, rules):
    """一个触发器管同表同事件的多条行级规则，逐条 SELECT RAISE。

    rules: [(消息, WHERE 条件)]，条件命中即中止写入。
    """
    checks = " ".join(
        f"SELECT RAISE(ABORT, '{msg}') WHERE {cond};" for msg, cond in rules
    )
    return (
        f"CREATE TRIGGER trg_check_{table}_{event} "
        f"BEFORE {event} ON {table} "
        f"BEGIN {checks} END"
    )
