"""事务内受影响对象收集（uow 提交前检查的底层基础设施）。

只把本次事务 flush 过的受管对象标识记到 session.info；不做查询、不依赖上层，
由 uow 最外层开启收集并在提交前交给命令层接线的提交前检查。
"""
from __future__ import annotations

TOUCHED_KEY = "_uow_touched"

# 纳入提交前核对的对象表；日志/审计/主数据不触发核对。
TRACKED_TABLES = frozenset({
    "sale_orders",
    "sale_items",
    "purchase_orders",
    "purchase_items",
    "sale_returns",
    "sale_return_items",
    "purchase_returns",
    "stock_moves",
    "inventory",
    "return_allocations",
    "receipts",
    "payments",
    "bank_accounts",
    "bank_transactions",
    "cash_flow_transactions",
    "opening_balances",
    "expenses",
    "invoices",
    "invoice_items",
    "account_moves",
    "account_move_lines",
    "fixed_assets",
    "fixed_asset_depreciations",
})


def reset_touched(db) -> None:
    db.info[TOUCHED_KEY] = {}


def clear_touched(db) -> None:
    db.info.pop(TOUCHED_KEY, None)


def note_flush(session) -> None:
    """SQLAlchemy after_flush 回调：把本次事务写入的受管对象记到 session.info。"""
    touched = session.info.get(TOUCHED_KEY)
    if touched is None:
        return
    for bucket, is_delete in (
        (session.new, False),
        (session.dirty, False),
        (session.deleted, True),
    ):
        for obj in bucket:
            table = getattr(obj, "__tablename__", None)
            if table not in TRACKED_TABLES:
                continue
            obj_id = getattr(obj, "id", None)
            if obj_id is None:
                continue
            entry = touched.setdefault(table, {"ids": set(), "deleted": set()})
            entry["ids"].add(int(obj_id))
            if is_delete:
                entry["deleted"].add(int(obj_id))


# Additional factual records for the impact-specific guard. The legacy affected
# object set above remains the existing reconciliation hook. Records are enabled
# only by an explicit impact frame; no global policy/authorizer is defined here.
IMPACT_FRAME_KEY = "_uow_impact_frame"
IMPACT_RECORDS_KEY = "_uow_impact_records"
IMPACT_FRAMES_KEY = "_uow_impact_frames"
IMPACT_ENVELOPE_KEY = "_uow_impact_envelope"
_IMPACT_PENDING_KEY = "_uow_impact_pending"
_IMPACT_SQL_COUNTS_KEY = "_uow_impact_sql_counts"
_IMPACT_AUDIT_PENDING_KEY = "_uow_impact_audit_pending"
_IMPACT_SEQUENCE_PENDING_KEY = "_uow_impact_sequence_pending"
_IMPACT_ACCOUNT_ID_PENDING_KEY = "_uow_impact_account_id_pending"


def _physical_identity(state, *, before=False):
    """Mapped primary key, including server-generated keys after SQL."""
    from sqlalchemy.orm.attributes import NO_VALUE
    if before and state.identity is not None:
        return state.identity
    values = tuple(state.attrs[state.mapper.get_property_by_column(column).key].loaded_value
                   for column in state.mapper.primary_key)
    return values if values and all(v is not NO_VALUE and v is not None for v in values) else None


def mapped_row_values(connection, state, keys, *, identity=None):
    """Read actual same-transaction columns without the ORM identity map.

    Expected values, unflushed objects and caller requests are never a source.
    Only mapped real columns selected by the observation/physical audit caller
    are read; relationships or computed adapter attributes are not copied.
    """
    from sqlalchemy import select
    identity = _physical_identity(state) if identity is None else identity
    if identity is None:
        return None
    mapper = state.mapper
    columns = [mapper.column_attrs[key].columns[0].label(key)
               for key in sorted(set(keys).intersection(mapper.column_attrs.keys()))]
    if not columns:
        return None
    row = connection.execute(select(*columns).where(*(
        column == value for column, value in zip(mapper.primary_key, identity)
    ))).mappings().one_or_none()
    return dict(row) if row is not None else None


def _permit_observation_keys(frame, table, operation):
    """Only names from the server's current plan; never permit expected values."""
    return frozenset(key for permit in getattr(getattr(frame, "plan", None), "permits", ())
                     if permit.table == table and permit.operation.value == operation
                     for key in (*permit.fields, *(name for name, _ in permit.expected_attrs)))


def observe_before_flush(session) -> None:
    """Capture actual pre-SQL row values and the bounded observation shape.

    Identity/date/relation fields and declared physical permit columns suffice
    for adapters. Missing old values are explicit uncertainty, not guessed.
    """
    frame = session.info.get(IMPACT_FRAME_KEY) or session.info.get(IMPACT_ENVELOPE_KEY)
    if frame is None:
        return
    from sqlalchemy import inspect
    pending = session.info.setdefault(_IMPACT_PENDING_KEY, [])
    transaction = session.get_nested_transaction() or session.get_transaction()
    for collection, operation in ((session.new, "insert"), (session.dirty, "update"), (session.deleted, "delete")):
        for obj in collection:
            state = inspect(obj)
            columns = tuple(state.mapper.column_attrs.keys())
            changed = frozenset(key for key in columns if state.attrs[key].history.has_changes())
            if operation == "update" and not changed:
                continue
            table = state.mapper.local_table.name
            keys = frozenset(key for key in columns if (
                key == "id" or key.endswith(("_id", "_uid", "_date", "_date_l1", "_type"))
                or key in {"source_type", "state", "status", "is_reversal", "is_reversed",
                           "period", "date_l1", "date", "reversed_entry_id", "allocation_status", "operation", "action", "journal_code", "year", "quantity_l4", "total_value_l4", "balance_l4",
                           "amount_l1", "amount_l2", "quantity_l1", "payment_method", "payment_status", "bank_allocation_status", "is_active"}
            ))
            if state.mapper.local_table.name == "pending_no_invoice_attempts":
                # Only ownership/generation/fingerprint metadata, not the
                # stored request JSON or any external evidence contents.
                keys |= frozenset(key for key in columns if key in {
                    "entry", "request_key", "request_fingerprint", "session_kind", "membership_generation",
                    "lifecycle_revision", "restore_epoch", "result_type", "status",
                })
            if state.mapper.local_table.name in {"accounts", "mcp_device_grants", "user_view_contexts", "user_accounts"}:
                keys |= frozenset(key for key in columns if key in {"lifecycle_state", "lifecycle_revision", "revoked_at", "membership_generation", "restore_epoch"})
            if state.mapper.local_table.name in {"bank_statements", "bank_statement_lines", "bank_reconciliations", "reconciliation_items"}:
                keys |= frozenset(key for key in columns if key in {"matched_tx_ids", "is_fee", "item_type", "direction", "source_ids", "source_dates", "action", "resolved", "resolved_in", "match_group_id"})
            if state.mapper.local_table.name in {"invoices", "invoice_items", "purchase_invoice_discrepancies"}:
                keys |= frozenset(key for key in columns if key in {"invoice_no", "invoice_code", "direction", "invoice_type", "is_red_invoice", "certification_date_l3", "certification_status_l3", "is_reversed", "invoice_total_l1", "purchase_total_l1", "difference_l1"})
            if state.mapper.local_table.name in {"personal_advances", "personal_advance_repayments", "personal_advance_repayment_allocations"}:
                keys |= frozenset(key for key in columns if key in {"advance_no", "repayment_status", "paid_amount_l4", "allocation_status", "is_reversed", "reversed_at"})
            if state.mapper.local_table.name == "stock_moves":
                keys |= frozenset(key for key in columns if key in {"adjustment_request_key", "adjustment_request_fingerprint", "adjustment_target_quantity", "adjustment_approved_requested", "total_cost_l2"})
            if state.mapper.local_table.name in {"sale_returns", "purchase_returns", "sale_return_items", "return_allocations"}:
                keys |= frozenset(key for key in columns if key in {
                    "quantity", "order_type", "return_type", "idempotency_key", "request_fingerprint",
                    "original_quantity", "current_cost", "original_cost", "total_with_tax_l1", "unit_price_l1", "tax_rate_l1",
                })
            # Only these declared tax evidence models require actual original
            # facts/active-control values in the effect observer. They remain
            # transaction-local and are not guessed from the handler result.
            if state.mapper.local_table.name in {'vat_declarations','surcharge_declarations','income_tax_declarations','tax_payment_registrations','historical_tax_evidence'}:
                evidence_fields = {'is_current','revision_reason','source_evidence','declared_at','period_start','period_end','tax_period',
                    'declared_vat_l1','vat_payable_l1','urban_construction_tax_l1','education_surcharge_l1','local_education_surcharge_l1','total_l1',
                    'actual_tax_payable_l1','reduction_amount_l1','declared_prepaid_cumulative_l1','special_business_prepaid_l1','tax_supplement_l1',
                    'declared_amount_l1','tax_office_query_date_l1','personal_payment_date_l1','payer_name_l1','declared_source_evidence','declared_date','date_relation_note',
                    'verification_status','unverified_fields','idempotency_key','source_reference','source_position','source_key','tax_name','record_type','payment_nature','amount','reported_date','payer_date','payer_name','payer_basis','notes','operator','income_type'}
                keys |= frozenset(evidence_fields.intersection(columns))
            if state.mapper.local_table.name == 'entity_qualification_facts':
                keys |= frozenset({'caliber','year','quarter','employee_count','total_assets_yuan','asset_input_text','asset_input_unit','industry_restricted','industry_source','small_micro_declared','source_file','source_location','verify_status','verify_note'}.intersection(columns))
            if state.mapper.local_table.name == 'accounts':
                keys |= frozenset({'name','taxpayer_type_l3','urban_tax_rate_tier_l3','income_tax_method_l3','vat_filing_cycle_l3','employee_count_l3','total_assets_l3'}.intersection(columns))
            if state.mapper.local_table.name == 'taxpayer_type_history':
                keys |= frozenset({'taxpayer_type_l3','effective_date','basis','confirmation_status','confirmed_at','is_initial','superseded_by_id'}.intersection(columns))
            if state.mapper.local_table.name in {'fixed_asset_depreciations','intangible_asset_amortizations'}:
                keys |= frozenset({'period','amount_l2','accumulated_before_l2','accumulated_after_l2'}.intersection(columns))
            if state.mapper.local_table.name in {'fixed_assets','intangible_assets'}:
                keys |= frozenset({'accumulated_depreciation_l4','accumulated_amortization_l4'}.intersection(columns))
            if state.mapper.local_table.name == 'account_periods':
                keys |= frozenset({'name','date_start','date_end','state','cost_closed','profit_closed','depreciation_done','estimate_reversed'}.intersection(columns))
            keys |= frozenset(columns).intersection(_permit_observation_keys(frame, table, operation))
            before = {}
            missing_before = set()
            prior_identity = _physical_identity(state, before=True)
            if operation != "insert":
                connection = session.connection(bind_arguments={"mapper": state.mapper})
                actual = mapped_row_values(connection, state, keys, identity=prior_identity)
                if actual is None:
                    missing_before.update(keys)
                else:
                    before = actual
                    missing_before.update(keys - before.keys())
            pending.append((frame, transaction, obj, operation, keys, before, missing_before, changed))



def observe_after_flush(session) -> None:
    """Record generated identity and actual resulting relation values after SQL."""
    from sqlalchemy import inspect
    from sqlalchemy.orm.attributes import NO_VALUE

    pending = session.info.pop(_IMPACT_PENDING_KEY, ())
    actual_counts = session.info.pop(_IMPACT_SQL_COUNTS_KEY, {})
    records = session.info.setdefault(IMPACT_RECORDS_KEY, []) if pending else None
    expected_counts = {}
    for frame, transaction, obj, operation, *_ in pending:
        table = inspect(obj).mapper.local_table.name
        key = (table, operation)
        expected_counts[key] = expected_counts.get(key, 0) + 1
    if pending and expected_counts != actual_counts:
        # A planned flush alone is not actual DML evidence. Every affected
        # operation/table count needs a matching real SQLite execution.
        frame, transaction, *_ = pending[0]
        records.append({"frame": frame, "transaction": transaction, "table": None,
                        "operation": "unresolved_dml", "reason": "orm_physical_count_mismatch"})
    for frame, transaction, obj, operation, keys, before, missing_before, changed in pending:
        state = inspect(obj)
        table = state.mapper.local_table.name
        connection = session.connection(bind_arguments={"mapper": state.mapper})
        actual = mapped_row_values(connection, state, keys)
        after = (actual or {}) if operation != "delete" else {}
        if operation == "update" and actual is not None and not missing_before:
            # ORM history can mark a nullable/expired column assigned to its
            # own persisted value as changed. Only an actual equal physical
            # pair proves a no-op; missing/unknown columns retain history.
            common = before.keys() & after.keys()
            physical = {key for key in common if before[key] != after[key]}
            # Mapper-generated onupdate timestamps are not explicit business
            # changes. An explicitly assigned timestamp remains observed.
            generated = {key for key in physical - changed
                         if state.mapper.column_attrs[key].columns[0].onupdate is not None}
            changed = frozenset((changed - common) | (physical - generated))
        if ((operation == "insert" and actual is None)
                or (operation == "update" and (actual is None or missing_before))
                or (operation == "delete" and (actual is not None or missing_before))):
            records.append({"frame": frame, "transaction": transaction, "table": table,
                            "operation": "unresolved_dml", "reason": "physical_row_snapshot_unverified"})
        row_id = getattr(obj, "id", None)
        if table in {"pending_no_invoice_attempts", "mcp_device_grants", "user_view_contexts", "deleted_ledger_identities", "business_pdf_originals"}:
            identity = state.identity
            # SQLAlchemy assigns a new object's state.identity after the
            # after_flush event, so take its single mapped actual PK attribute
            # only if present and physical DML was independently counted.
            mapper_pk = state.mapper.primary_key
            value = state.attrs[mapper_pk[0].key].loaded_value if len(mapper_pk) == 1 else NO_VALUE
            row_id = identity[0] if identity is not None and len(identity) == 1 else (
                value if value is not NO_VALUE else None)

        records.append({
            "frame": frame, "transaction": transaction, "table": table,
            "row_id": row_id, "operation": operation,
            "before": before, "after": after, "changed_fields": changed,
            "missing_before": frozenset(missing_before),
            "missing_after": keys - after.keys() if operation != "delete" else frozenset(),
        })


def discard_rolled_back_observations(session, rolled_back_transaction) -> None:
    """Nested preview savepoints must not become claimed real posting effects."""
    def belongs(transaction):
        while transaction is not None:
            if transaction is rolled_back_transaction:
                return True
            transaction = transaction.parent
        return False

    if IMPACT_FRAMES_KEY in session.info:
        session.info[IMPACT_FRAMES_KEY] = [
            frame for frame in session.info[IMPACT_FRAMES_KEY]
            if not belongs(getattr(frame, "transaction", None))
        ]
        active = session.info.get(IMPACT_FRAME_KEY)
        if active is not None and belongs(getattr(active, "transaction", None)):
            parent = getattr(active, "parent", None)
            if parent is None:
                session.info.pop(IMPACT_FRAME_KEY, None)
            else:
                session.info[IMPACT_FRAME_KEY] = parent
    if IMPACT_RECORDS_KEY in session.info:
        session.info[IMPACT_RECORDS_KEY] = [
            record for record in session.info[IMPACT_RECORDS_KEY] if not belongs(record["transaction"])
        ]
    if _IMPACT_PENDING_KEY in session.info:
        session.info[_IMPACT_PENDING_KEY] = [
            pending for pending in session.info[_IMPACT_PENDING_KEY] if not belongs(pending[1])
        ]
    session.info.pop(_IMPACT_SQL_COUNTS_KEY, None)
    session.info.pop(_IMPACT_AUDIT_PENDING_KEY, None)
    session.info.pop(_IMPACT_SEQUENCE_PENDING_KEY, None)
    session.info.pop(_IMPACT_ACCOUNT_ID_PENDING_KEY, None)


def clear_impact_observations(session) -> None:
    for key in (IMPACT_FRAME_KEY, IMPACT_RECORDS_KEY, IMPACT_FRAMES_KEY, IMPACT_ENVELOPE_KEY,
                _IMPACT_PENDING_KEY, _IMPACT_SQL_COUNTS_KEY, _IMPACT_AUDIT_PENDING_KEY, _IMPACT_SEQUENCE_PENDING_KEY, _IMPACT_ACCOUNT_ID_PENDING_KEY):
        session.info.pop(key, None)




def _actual_effect_context(session):
    frame = session.info.get(IMPACT_FRAME_KEY) or session.info.get(IMPACT_ENVELOPE_KEY)
    return frame, session.get_nested_transaction() or session.get_transaction()


def _unresolved_execution(session, table, reason):
    frame, transaction = _actual_effect_context(session)
    if frame is not None:
        session.info.setdefault(IMPACT_RECORDS_KEY, []).append({
            "frame": frame, "transaction": transaction, "table": table,
            "operation": "unresolved_dml", "reason": reason,
        })


def note_executed_dml(connection, *, table=None, operation=None, rowcount=None,
                      executemany=False, context=None):
    """Physical successful DML, called once by T1's real after_cursor_execute.

    ORM flushes must agree with observed pending table/operation and affected
    count; Core automatic audit is explicitly correlated with its actual PK.
    Every other case remains an unresolved effect. Never copy SQL/parameters.
    """
    from uow import active_impact_session
    from sqlalchemy import inspect

    session = active_impact_session(connection)
    if session is None:
        return
    audit = session.info.get(_IMPACT_AUDIT_PENDING_KEY)
    if audit is not None and table == "audit_logs" and operation == "insert":
        if not audit["executed"] and not executemany and rowcount in (0, 1, -1):
            audit["executed"] = True
            return
        _unresolved_execution(session, table, "ambiguous_core_audit")
        return
    account_id = session.info.get(_IMPACT_ACCOUNT_ID_PENDING_KEY)
    if account_id is not None and table == "account_id_high_water" and operation == "insert":
        if not account_id["executed"] and not executemany and rowcount in (0, 1, -1):
            account_id["executed"] = True
            return
        _unresolved_execution(session, table, "ambiguous_core_account_id")
        return
    sequence = session.info.get(_IMPACT_SEQUENCE_PENDING_KEY)
    if sequence is not None and table == "document_sequences" and operation == "insert":
        if not sequence["executed"] and not executemany and rowcount in (0, 1, -1):
            sequence["executed"] = True
            return
        _unresolved_execution(session, table, "ambiguous_core_sequence")
        return
    pending = session.info.get(_IMPACT_PENDING_KEY, ())
    expected = sum(1 for item in pending if inspect(item[2]).mapper.local_table.name == table and item[3] == operation)
    if expected == 0:
        _unresolved_execution(session, table, "not_an_observed_flush")
        return
    # SQLite INSERT RETURNING may expose cursor.rowcount=0 until rows are
    # fetched; one ordinary statement is still one candidate insert. Exact
    # flush identities, final row proof and total counts independently agree.
    if type(rowcount) is int and rowcount > 0:
        count = rowcount
    elif operation == "insert" and rowcount in (0, -1) and (
        not executemany or (
            rowcount == 0 and getattr(context, "isinsert", False)
            and isinstance(getattr(context, "_insertmanyvalues_rows", None), list)
        )
    ):
        # SQLite ordered INSERT RETURNING emits one successful cursor execution
        # per pending ORM row despite executemany=True and rowcount=0. A true
        # multi-row batch with no affected count will still fail total matching
        # rather than guess missing rows.
        count = 1
    else:
        _unresolved_execution(session, table, "physical_rowcount_unknown")
        return
    counts = session.info.setdefault(_IMPACT_SQL_COUNTS_KEY, {})
    key = (table, operation)
    counts[key] = counts.get(key, 0) + count
    if counts[key] > expected:
        _unresolved_execution(session, table, "extra_physical_rows")


def begin_core_audit(session, *, account_id, entity_type, entity_id, action):
    frame, transaction = _actual_effect_context(session)
    if frame is None:
        return False
    if _IMPACT_AUDIT_PENDING_KEY in session.info:
        _unresolved_execution(session, "audit_logs", "nested_core_audit")
        return False
    session.info[_IMPACT_AUDIT_PENDING_KEY] = {
        "frame": frame, "transaction": transaction, "account_id": account_id,
        "entity_type": entity_type, "entity_id": entity_id, "action": action, "executed": False,
    }
    return True


def complete_core_audit(session, audit_id):
    pending = session.info.pop(_IMPACT_AUDIT_PENDING_KEY, None)
    if pending is None:
        return
    if not pending["executed"] or type(audit_id) is not int or audit_id <= 0:
        _unresolved_execution(session, "audit_logs", "core_audit_not_proven")
        return
    from models import AuditLog
    from sqlalchemy import select
    table = AuditLog.__table__
    fields = ("account_id", "entity_type", "entity_id", "action")
    actual = session.connection().execute(select(*(table.c[key] for key in fields))
                 .where(table.c.id == audit_id)).mappings().one_or_none()
    if actual is None or any(actual[key] != pending[key] for key in fields):
        _unresolved_execution(session, "audit_logs", "core_audit_actual_row_mismatch")
        return
    session.info.setdefault(IMPACT_RECORDS_KEY, []).append({
        "frame": pending["frame"], "transaction": pending["transaction"], "table": "audit_logs",
        "row_id": audit_id, "operation": "insert", "before": {},
        "after": dict(actual), "changed_fields": frozenset(fields),
    })



def begin_core_sequence(session, *, account_id, doc_type, period_key, previous):
    frame, transaction = _actual_effect_context(session)
    if frame is None:
        return False
    if _IMPACT_SEQUENCE_PENDING_KEY in session.info:
        _unresolved_execution(session, "document_sequences", "nested_core_sequence")
        return False
    session.info[_IMPACT_SEQUENCE_PENDING_KEY] = {
        "frame": frame, "transaction": transaction, "account_id": account_id,
        "doc_type": doc_type, "period_key": period_key, "executed": False,
        "previous": previous,
    }
    return True


def complete_core_sequence(session, identity, last_number):
    pending = session.info.pop(_IMPACT_SEQUENCE_PENDING_KEY, None)
    if pending is None:
        return
    previous = pending["previous"]
    expected = 1 if previous is None else previous[1] + 1
    if (not pending["executed"] or type(identity) is not int or identity <= 0 or last_number != expected
            or (previous is not None and identity != previous[0])):
        _unresolved_execution(session, "document_sequences", "core_sequence_not_proven")
        return
    from models import DocumentSequence
    from sqlalchemy import select
    table = DocumentSequence.__table__
    keys = ("account_id", "doc_type", "period_key", "last_number")
    actual = session.connection().execute(select(*(table.c[key] for key in keys))
                 .where(table.c.id == identity)).mappings().one_or_none()
    common = {key: pending[key] for key in keys[:-1]}
    if actual is None or dict(actual) != {**common, "last_number": last_number}:
        _unresolved_execution(session, "document_sequences", "core_sequence_actual_row_mismatch")
        return
    session.info.setdefault(IMPACT_RECORDS_KEY, []).append({
        "frame": pending["frame"], "transaction": pending["transaction"], "table": "document_sequences",
        "row_id": identity, "operation": "insert" if previous is None else "update",
        "before": {} if previous is None else {**common, "last_number": previous[1]},
        "after": dict(actual), "changed_fields": frozenset({"last_number", "updated_at"}),
    })


def begin_core_account_id(connection, *, previous, current_max, explicit):
    from uow import active_impact_session
    session = active_impact_session(connection)
    if session is None:
        return None
    frame, transaction = _actual_effect_context(session)
    if (frame is None or frame.plan.command_name != "CreateAccount" or explicit is not None
            or _IMPACT_ACCOUNT_ID_PENDING_KEY in session.info):
        _unresolved_execution(session, "account_id_high_water", "unexpected_account_id_allocation")
        return None
    session.info[_IMPACT_ACCOUNT_ID_PENDING_KEY] = {
        "frame": frame, "transaction": transaction, "prior": previous,
        "expected": max((previous or 0) + 1, current_max + 1), "executed": False,
    }
    return session


def complete_core_account_id(session, identity):
    rec = session.info.pop(_IMPACT_ACCOUNT_ID_PENDING_KEY, None)
    if rec is None:
        return
    if not rec["executed"] or type(identity) is not int or identity != rec["expected"]:
        _unresolved_execution(session, "account_id_high_water", "core_account_id_not_proven")
        return
    session.info.setdefault(IMPACT_RECORDS_KEY, []).append({
        "frame": rec["frame"], "transaction": rec["transaction"], "table": "account_id_high_water",
        "row_id": 1, "operation": "insert" if rec["prior"] is None else "update",
        "before": {} if rec["prior"] is None else {"max_account_id": rec["prior"]},
        "after": {"max_account_id": identity}, "changed_fields": frozenset({"max_account_id"}),
    })
