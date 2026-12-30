"""Physical contract for new identities, actual references and durable evidence.

Add only missing declared constraints in the approved copy. Existing ambiguous
values or contradictory structures must not be relabelled just to open a ledger.
"""
from sqlalchemy import CheckConstraint, UniqueConstraint, inspect
from sqlalchemy.schema import CreateIndex

_REQUIRED_UNIQUE = frozenset({
    "uq_active_business_image",
    "uq_user_accounts_grant_uid",
    "uq_stock_moves_account_adjustment_request",
    "uq_sale_returns_request",
    "uq_purchase_returns_request",
    "uq_tax_payment_registrations_account_idempotency",
    "uq_account_moves_tax_declaration_effect",
    "uq_vat_declaration_period_active",
    "uq_surcharge_declaration_period_active",
    "uq_income_tax_declaration_period_active",
    "uq_purchase_orders_source_invoice",
    "uq_sale_orders_source_invoice",
})
_REQUIRED_LOOKUPS = frozenset({
    "ix_bank_reconciliations_statement_id",
    "ix_account_moves_account_period_id",
})

# SQLite's generic ADD COLUMN does not install model ForeignKeys. These new
# references are all nullable, so the exact physical reference can be installed
# before generic column migration while preserving every previously unknown value.
_ADDITIVE_REFERENCES = {
    ("purchase_orders", "source_invoice_id"): ("invoices", "id"),
    ("sale_orders", "source_invoice_id"): ("invoices", "id"),
    ("bank_reconciliations", "statement_id"): ("bank_statements", "id"),
    ("account_moves", "account_period_id"): ("account_periods", "id"),
}
_NEW_TABLES = frozenset({
    "deleted_ledger_identities", "account_id_high_water", "user_view_contexts",
    "mcp_device_grants", "opening_balance_bank_allocations",
    "business_image_attachments", "business_pdf_originals", "pending_no_invoice_attempts",
})
# Old tables remain untouched; their actual declared identity/evidence key must
# either already exist or allow unambiguous unique-index creation (no dedup/backfill).
_KEY_TABLES = _NEW_TABLES | frozenset({
    "user_tokens", "user_accounts", "historical_tax_evidence", "todo_decisions",
    "vat_declarations", "surcharge_declarations", "income_tax_declarations",
    "report_versions", "report_evidence", "report_evidence_reviews", "report_receipt_claims",
    "report_source_links", "report_warnings", "report_baseline_decisions", "report_explanation_drafts",
})


def _quote(con, value):
    return con.dialect.identifier_preparer.quote(value)


def _declared(metadata, dialect):
    required = _REQUIRED_UNIQUE | _REQUIRED_LOOKUPS
    indexes = {index.name: index for table in metadata.tables.values() for index in table.indexes
               if index.name in required and bool(index.unique) == (index.name in _REQUIRED_UNIQUE)}
    return ({name: str(CreateIndex(index).compile(dialect=dialect)) for name, index in indexes.items()},
            required - indexes.keys())


def _normalize(sql):
    return "".join(sql.casefold().split()).replace("ifnotexists", "", 1)


def _actual(con):
    return dict(con.exec_driver_sql("SELECT name,sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL").all())


def _model_reference(metadata, table, column, target):
    source = metadata.tables.get(table)
    if source is None or column not in source.c:
        return None
    field = source.c[column]
    if not field.nullable or len(field.foreign_keys) != 1:
        return None
    fk = next(iter(field.foreign_keys))
    return field if fk.target_fullname == ".".join(target) else None


def _references(con, table):
    return {(tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
            for item in inspect(con).get_foreign_keys(table)}


def _reference_matches(con, table, column, target):
    return ((column,), target[0], (target[1],)) in _references(con, table)


def ensure_additive_references(engine, metadata):
    """Before generic migration, install the four post-reform nullable actual FKs."""
    with engine.begin() as con:
        con.exec_driver_sql("BEGIN IMMEDIATE")
        for (table, column), target in sorted(_ADDITIVE_REFERENCES.items()):
            field = _model_reference(metadata, table, column, target)
            if field is None:
                raise RuntimeError(f"正式原单关联缺模型声明：{table}.{column}")
            installed = {item["name"]: item for item in inspect(con).get_columns(table)}
            if column not in installed:
                table_name, column_name = _quote(con, table), _quote(con, column)
                parent, key = (_quote(con, item) for item in target)
                # NULL is the only old fact. No lookup by number/date/amount or backfill.
                con.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN {column_name} "
                                    f"{field.type.compile(con.dialect)} REFERENCES {parent}({key})")
            elif not installed[column]["nullable"]:
                raise RuntimeError(f"历史原单关联必须允许未核对的NULL：{table}.{column}")
            if not _reference_matches(con, table, column, target):
                raise RuntimeError(f"已有同名列但真实外键不符，不能自动重建原事实：{table}.{column}")


def _actual_full_unique(con, table):
    """Include SQLite autoindexes and previously installed named unique indexes."""
    result = set()
    for row in con.exec_driver_sql(f"PRAGMA index_list({_quote(con, table)})").mappings():
        if row["unique"] and not row["partial"]:
            name = _quote(con, row["name"])
            columns = tuple(item["name"] for item in con.exec_driver_sql(
                f"PRAGMA index_info({name})").mappings())
            if columns and all(columns):
                result.add(columns)
    return result


def _unique_keys(table):
    return {tuple(column.name for column in constraint.columns): constraint.name
            for constraint in table.constraints if isinstance(constraint, UniqueConstraint)}


def _unique_name(table, columns, named):
    if named:
        return named
    if (table, columns) == ("user_tokens", ("session_uid",)):
        return "uq_user_tokens_session_uid"
    return "uq_formal_" + table + "_" + "_".join(columns)


def _key_problems(con, metadata):
    problems = []
    inspector = inspect(con)
    for name in sorted(_KEY_TABLES):
        table = metadata.tables.get(name)
        if table is None or not inspector.has_table(name):
            problems.append(f"正式身份/原件表缺失 {name}")
            continue
        expected_pk = tuple(column.name for column in table.primary_key.columns)
        actual_pk = tuple(inspector.get_pk_constraint(name).get("constrained_columns") or ())
        if expected_pk != actual_pk:
            problems.append(f"正式主键缺失或定义不符 {name}")
        actual_keys = _actual_full_unique(con, name)
        for colnames in sorted(_unique_keys(table)):
            if colnames not in actual_keys:
                problems.append(f"正式实际唯一关系缺失 {name}({','.join(colnames)})")
        if name not in _NEW_TABLES:
            # Existing historical types/legacy unrelated references are not
            # guessed into a new schema. Newly introduced tables are checked
            # completely below, and additive references separately.
            continue
        installed = {item["name"]: item for item in inspector.get_columns(name)}
        for column in table.columns:
            field = installed.get(column.name)
            integer_pk = column.primary_key and column.type.compile(con.dialect).upper() == "INTEGER"
            if (field is None or (not integer_pk and bool(field["nullable"]) != column.nullable)):
                problems.append(f"正式原件字段非空约束缺失或不符 {name}.{column.name}")
        actual_refs = _references(con, name)
        for foreign in table.foreign_key_constraints:
            parent = foreign.referred_table.name
            key = (tuple(element.parent.name for element in foreign.elements), parent,
                   tuple(element.column.name for element in foreign.elements))
            if key not in actual_refs:
                problems.append(f"正式原件关系缺失 {name}({','.join(key[0])})")
        checks = {item["name"]: item["sqltext"] for item in inspector.get_check_constraints(name)}
        for check in (item for item in table.constraints if isinstance(item, CheckConstraint)):
            installed_sql = checks.get(check.name)
            if installed_sql is None or _normalize(installed_sql) != _normalize(str(check.sqltext)):
                problems.append(f"正式原件行约束缺失或不符 {name}.{check.name}")
    return problems


def schema_problems(con, metadata):
    required, missing_model = _declared(metadata, con.dialect)
    installed = _actual(con)
    errors = [f"正式业务识别索引没有模型声明 {name}" for name in sorted(missing_model)]
    for name, sql in sorted(required.items()):
        actual = installed.get(name)
        if actual is None or _normalize(actual) != _normalize(sql):
            errors.append(f"正式业务识别索引缺失或定义不符 {name}")
    for (table, column), target in sorted(_ADDITIVE_REFERENCES.items()):
        if (_model_reference(metadata, table, column, target) is None
                or not inspect(con).has_table(table) or not _reference_matches(con, table, column, target)
                or not any(item["name"] == column and item["nullable"] for item in inspect(con).get_columns(table))):
            errors.append(f"正式可空原单外键缺失或不符 {table}.{column}")
    errors.extend(_key_problems(con, metadata))
    return errors


def run(engine, metadata):
    """Add missing keys exactly. Duplicates or incompatible definitions abort the copy."""
    with engine.begin() as con:
        con.exec_driver_sql("BEGIN IMMEDIATE")
        required, missing_model = _declared(metadata, con.dialect)
        if missing_model:
            raise RuntimeError("正式索引没有模型声明：" + "、".join(sorted(missing_model)))
        installed = _actual(con)
        for name, sql in sorted(required.items()):
            actual = installed.get(name)
            if actual is None:
                con.exec_driver_sql(sql)
            elif _normalize(actual) != _normalize(sql):
                raise RuntimeError("已有正式索引定义不符，须独立核对：" + name)
        for name in sorted(_KEY_TABLES):
            table = metadata.tables.get(name)
            if table is None or not inspect(con).has_table(name):
                raise RuntimeError("正式证据表未登记：" + name)
            actual_keys = _actual_full_unique(con, name)
            for colnames, named in sorted(_unique_keys(table).items()):
                if colnames not in actual_keys:
                    # The unique index is the declared constraint's equivalent;
                    # it cannot succeed over contradictory existing rows.
                    index_name = _quote(con, _unique_name(name, colnames, named))
                    quoted_columns = ",".join(_quote(con, column) for column in colnames)
                    con.exec_driver_sql(f"CREATE UNIQUE INDEX {index_name} "
                                        f"ON {_quote(con, name)} ({quoted_columns})")
        problems = schema_problems(con, metadata)
        if problems:
            raise RuntimeError("正式身份及证据结构未核实：" + "；".join(problems))
