"""收件父级只声明本账真实原单、事实草稿/凭据与其审计；财务以已登记子命令为准。"""
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, LedgerScope, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)
from enums import IntakeStatus
from errors import BusinessError, ErrorCode
from operation_result import EntityType


ROOT = "invoice_intakes"
FACTS = "intake_businesses"
EXTRACTED = "invoice_intake_extractions"
INTAKE_LOG = "invoice_intake"
AUDIT = "operation_logs"
_AUDIT_ATTR = "_intake_command_audit"
_FACE = frozenset({"invoice_no", "direction", "invoice_type", "counterparty_name", "seller_name",
                   "buyer_name", "issue_date", "business_date", "tax_rate", "amount_without_tax",
                   "tax_amount", "amount_with_tax", "notes", "status", "invoice_id", "updated_at"})
_FACT_FIELDS = frozenset({"revision", "facts", "history", "status", "preview_token", "preview_fingerprint",
                          "preview_authority", "preview", "last_error", "updated_at"})
_EXTRACTION_FIELDS = frozenset({"result", "updated_at"})
_PREVIEW_FIELDS = frozenset({"status", "preview_token", "preview_fingerprint", "preview_authority",
                             "last_error", "preview", "result", "updated_at"})
_POST_FIELDS = frozenset({"status", "invoice_id", "updated_at"})


def audited_intake(result, operation, identity, detail):
    """记录归属于本派发的待落审计；统一CommandContract实际同事务写日志。"""
    record = AuditRecord(operation=operation, entity_type=INTAKE_LOG, entity_id=identity, detail=detail)
    if isinstance(result, dict):
        result[_AUDIT_ATTR] = record
    else:
        setattr(result, _AUDIT_ATTR, record)
    return result


def _audit(_cmd, _db, result):
    if isinstance(result, dict):
        record = result.pop(_AUDIT_ATTR, None)
    else:
        record = getattr(result, _AUDIT_ATTR, None)
        if record is not None:
            delattr(result, _AUDIT_ATTR)
    return (record,) if record is not None else ()


def _validate(cmd, db):
    if type(cmd).__name__ == "CreateInvoiceIntake":
        from enums import IntakeSource
        from errors import invoice_input_error

        if cmd.source not in (IntakeSource.UPLOAD, IntakeSource.ASSISTANT, IntakeSource.MANUAL):
            raise invoice_input_error("source", "未知收件来源", value=cmd.source)
    else:
        from crud.intake_business import require_intake
        require_intake(db, cmd.account_id, cmd.intake_id)


def intake_evidence_contract():
    return CommandContract(validation=(ValidationCheck("本账收件来源或实际原单", _validate),),
                           audit=_audit, impact=ImpactDecl(_resolve, _result, _observe))


def _children(db, scope, intake, facts):
    """按同一可信事实明确计划哪一种实际会计子命令，不按操作名放行全部财务。"""
    from services.intake_business import validate_business

    if facts is None:
        return frozenset()
    try:
        valid = validate_business(db, scope.account_id, intake, facts.facts)
    except BusinessError:
        # 业务入口仍可保留明确失败的草稿与审计，不能执行财务子命令。
        return frozenset()
    kind = valid.business_kind
    settlement = valid.settlement
    if kind == EntityType.EXPENSE.value:
        permitted = {"CreateExpense"}
        if valid.has_invoice:
            permitted.add("CreateInvoice")
    elif kind == EntityType.FIXED_ASSET.value:
        permitted = {"CreateInvoiceWithFixedAsset"}
    elif kind in ("sale", "purchase"):
        permitted = {"CreateInvoice"}
    else:
        return frozenset()
    if settlement == "personal":
        permitted.add("CreatePersonalAdvance")
    elif settlement == "company":
        permitted.add("CreateReceipt" if kind == "sale" else "CreatePayment")
    return frozenset(permitted)


def _root_update(name, ref, fields, *, min_count=0, max_count=1):
    return WritePermit(name, ROOT, Operation.UPDATE, WriteRole.EVIDENCE, row_refs=frozenset({ref}),
                       fields=fields, min_count=min_count, max_count=max_count)


def _child_effect(name, table, operation, root, *, row=None, fields=frozenset(), min_count=0, max_count=1):
    return WritePermit(name, table, operation, WriteRole.EVIDENCE,
                       relation_refs=frozenset({root}),
                       row_refs=frozenset({RowRef(table, row.id)}) if row else frozenset(),
                       fields=fields, min_count=min_count, max_count=max_count)


def _audit_effect(op, *, minimum=0):
    return WritePermit("audit_" + op, AUDIT, Operation.INSERT, WriteRole.AUDIT, relation_slots=("intake",),
                       expected_attrs=(("operation", op), ("entity_type", INTAKE_LOG)),
                       min_count=minimum, max_count=1)


def _existing_creation(cmd, db, scope):
    from crud.intake import matching_numbers
    from schemas.invoice import normalize_invoice_no
    from schemas.intake import clean_intake_text

    number = clean_intake_text(cmd.changes.get("invoice_no"))
    found = matching_numbers(db, scope.account_id, normalize_invoice_no(number)) if number else []
    return found[0] if len(found) == 1 else None


def _resolve(cmd, db, scope: LedgerScope):
    from crud.intake_business import get_business, require_intake

    name = type(cmd).__name__
    reason = "收件父级只处理授权证据；正式会计事实由已登记、实际通过门卫的子命令负责。"
    if name == "CreateInvoiceIntake":
        existing = _existing_creation(cmd, db, scope)
        if existing is not None:
            prior = RowRef(ROOT, existing.id)
            return ImpactPlan(name, scope, ImpactKind.READ_ONLY, frozenset(), (),
                              result_slots=frozenset({"intake"}), no_financial_effect_reason=reason,
                              proven_replay_refs=(("intake", prior),))
        return ImpactPlan(name, scope, ImpactKind.EVIDENCE, frozenset(), (
            WritePermit("original_draft", ROOT, Operation.INSERT, WriteRole.EVIDENCE,
                        result_slot="intake", min_count=1, max_count=1),
            WritePermit("original_face", ROOT, Operation.UPDATE, WriteRole.EVIDENCE,
                        row_slot="intake", fields=_FACE, max_count=1),
            _audit_effect("create", minimum=1)), result_slots=frozenset({"intake"}),
            no_financial_effect_reason=reason)

    item = require_intake(db, scope.account_id, cmd.intake_id)
    root = RowRef(ROOT, item.id)
    permits = []
    children = frozenset()
    absent = frozenset()
    replay_refs = ()
    # 仅首次 INSERT 可建立子行 intake_id，真实关联仍须匹配已授权原件；后续 UPDATE 不可换绑。
    if name == "ExtractInvoiceIntake":
        extracted = item.extraction
        permits.extend((_child_effect("extraction", EXTRACTED,
            Operation.UPDATE if extracted else Operation.INSERT, root,
            row=extracted, fields=_EXTRACTION_FIELDS if extracted else _EXTRACTION_FIELDS | {"intake_id"},
            min_count=0 if extracted else 1),
            _audit_effect("extract", minimum=1)))
    elif name in ("UpdateInvoiceIntake", "UpdateIntakeNotes"):
        editing_notes = name == "UpdateIntakeNotes"
        permits.extend((_root_update("draft_update", root, frozenset({"notes", "updated_at"}) if editing_notes else _FACE),
                        _audit_effect("update_notes" if editing_notes else "update", minimum=1)))
    elif name == "DeleteInvoiceIntake":
        facts = get_business(db, scope.account_id, item.id)
        permits.extend((WritePermit("delete_draft", ROOT, Operation.DELETE, WriteRole.EVIDENCE,
                                    row_refs=frozenset({root}), min_count=1, max_count=1),
                        _audit_effect("delete", minimum=1)))
        for row, table in ((facts, FACTS), (item.extraction, EXTRACTED)):
            if row is not None:
                permits.append(_child_effect("delete_" + table, table, Operation.DELETE, root, row=row, min_count=1))
        absent = frozenset({"intake"})
    elif name == "PostInvoiceIntake":
        if item.invoice_id and item.status in (IntakeStatus.POSTED, IntakeStatus.LINKED):
            replay_refs = (("intake", root),)
        else:
            permits.extend((_root_update("posted_face", root, _POST_FIELDS, min_count=1),
                            _audit_effect("post"), _audit_effect("link")))
            children = frozenset({"CreateInvoice"})
    elif name in ("SaveIntakeBusinessFacts", "PreviewIntakeBusiness", "ExecuteIntakeBusiness"):
        facts = get_business(db, scope.account_id, item.id)
        if name == "SaveIntakeBusinessFacts":
            permits.extend((_child_effect("record_facts", FACTS, Operation.UPDATE if facts else Operation.INSERT,
                root, row=facts, fields=_FACT_FIELDS if facts else _FACT_FIELDS | {"intake_id"},
                min_count=1), _audit_effect("confirm_facts", minimum=1)))
        elif facts is not None:
            exact = name == "ExecuteIntakeBusiness"
            if exact and facts.status == "executed":
                replay_refs = (("intake", root),)
            else:
                children = _children(db, scope, item, facts)
                permits.append(_child_effect("attempt", FACTS, Operation.UPDATE, root, row=facts, fields=_PREVIEW_FIELDS,
                                           min_count=1, max_count=2 if exact else 1))
                if exact:
                    permits.append(_root_update("attach_receipt", root, _POST_FIELDS))
                permits.extend((_audit_effect("execute" if exact else "preview"), _audit_effect("failed")))
    else:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "收件命令未登记确切影响。"})
    return ImpactPlan(name, scope, ImpactKind.EVIDENCE if permits else ImpactKind.READ_ONLY, frozenset(), tuple(permits),
                      result_slots=frozenset({"intake"}), children=children, no_financial_effect_reason=reason,
                      absent_slots=absent, proven_replay_refs=replay_refs)


def _result(cmd, db, result, scope):
    import models

    name = type(cmd).__name__
    if name == "CreateInvoiceIntake":
        identity = result.id
    else:
        identity = cmd.intake_id
    found = db.get(models.InvoiceIntake, identity)
    if name == "DeleteInvoiceIntake":
        return (ResultProof("intake", RowRef(ROOT, identity), scope, found is not None, verified=found is None),)
    verified = found is not None and found.account_id == scope.account_id
    if verified and found.invoice_id:
        invoice = db.get(models.Invoice, found.invoice_id)
        verified = invoice is not None and invoice.account_id == scope.account_id
    if verified and name == "ExecuteIntakeBusiness" and result.status == "executed":
        actual = db.query(models.IntakeBusiness).filter_by(intake_id=identity).one_or_none()
        roots = {EntityType.EXPENSE.value: models.Expense, EntityType.SALE_ORDER.value: models.SaleOrder,
                 EntityType.PURCHASE_ORDER.value: models.PurchaseOrder, EntityType.FIXED_ASSET.value: models.FixedAsset}
        refs = actual.result if actual is not None else None
        root_type = roots.get(refs.get("business_type")) if isinstance(refs, dict) else None
        root_id = refs.get("business_id") if root_type is not None else None
        actual_root = db.get(root_type, root_id) if type(root_id) is int and root_id > 0 else None
        verified = actual_root is not None and actual_root.account_id == scope.account_id
        if verified:
            documented = actual.facts
            final_kind = refs.get("business_type")
            reviewed_kind = documented.get("business_kind")
            expected_kind = {"sale": EntityType.SALE_ORDER.value, "purchase": EntityType.PURCHASE_ORDER.value,
                             EntityType.EXPENSE.value: EntityType.EXPENSE.value,
                             EntityType.FIXED_ASSET.value: EntityType.FIXED_ASSET.value}.get(reviewed_kind)
            expected_invoice = reviewed_kind != EntityType.EXPENSE.value or documented.get("has_invoice") is True
            verified = final_kind == expected_kind and bool(refs.get("invoice_id")) == expected_invoice
            verified = verified and refs.get("invoice_id") == found.invoice_id
            expected_settlement = {"personal": "personal_advance_id",
                "company": "receipt_id" if reviewed_kind == "sale" else "payment_id"}.get(documented.get("settlement"))
            linked_cls = {"payment_id": models.Payment, "receipt_id": models.Receipt,
                          "personal_advance_id": models.PersonalAdvance}
            if verified:
                for key, cls in linked_cls.items():
                    positive = refs.get(key)
                    if key != expected_settlement:
                        verified = verified and positive is None
                    else:
                        linked = db.get(cls, positive) if type(positive) is int and positive > 0 else None
                        if linked is None or linked.account_id != scope.account_id:
                            verified = False
                            continue
                        verified = verified and getattr(linked, "settled_entity_id", None) == root_id
                        verified = verified and getattr(linked, "settled_entity_type", None) == final_kind

    return (ResultProof("intake", RowRef(ROOT, identity), scope, found is not None, verified=verified),)


def _observe(db, records, scope):
    import models

    writes, rejected = [], []
    deleted_roots = {
        record["row_id"]: record.get("before", {}).get("account_id")
        for record in records if record.get("table") == ROOT and record.get("operation") == "delete"
    }
    for record in records:
        table, identity, operation = record.get("table"), record.get("row_id"), record.get("operation")
        if not table or type(identity) is not int or identity <= 0 or operation not in ("insert", "update", "delete"):
            rejected.append(ImpactViolation("UNOBSERVED_WRITE", table or "", detail="未确定实际证据写入"))
            continue
        ref = RowRef(table, identity)
        before, after = record.get("before", {}), record.get("after", {})
        facts = after or before
        link, attrs = frozenset(), ()
        role = WriteRole.EVIDENCE
        if table == ROOT:
            belongs = facts.get("account_id") == scope.account_id and (
                operation == "insert" or before.get("account_id") == scope.account_id)
        elif table in (FACTS, EXTRACTED) or table == AUDIT and operation == "insert":
            if table == AUDIT:
                parent = facts.get("entity_id")
                role = WriteRole.AUDIT
                attrs = (("entity_type", facts.get("entity_type")), ("operation", facts.get("operation")))
                belongs = facts.get("entity_type") == INTAKE_LOG and facts.get("account_id") == scope.account_id
            else:
                parent = facts.get("intake_id")
                belongs = operation == "insert" or before.get("intake_id") == parent
            root = db.get(models.InvoiceIntake, parent) if type(parent) is int and parent > 0 else None
            belongs = belongs and (root.account_id if root is not None else deleted_roots.get(parent)) == scope.account_id
            if belongs:
                link = frozenset({RowRef(ROOT, parent)})
        else:
            rejected.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref))
            continue
        if not belongs:
            rejected.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref))
            continue
        writes.append(ObservedWrite(table, ref, Operation(operation), role, scope,
            changed_fields=record["changed_fields"], related=link, attributes=attrs))
    if writes and sum(write.role is WriteRole.AUDIT for write in writes) != 1:
        rejected.append(ImpactViolation("EFFECT_CARDINALITY", AUDIT, detail="收件一次确切审计"))
    return tuple(writes), tuple(rejected)
