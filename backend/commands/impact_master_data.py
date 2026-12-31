"""Shared actual-impact adapter for proven non-financial master CRUD.

Positive opening inventory/bank balances are not master-data creation.
Existing history is protected by each business command's canonical guard.
The adapter confirms actual owned row identity, deletes only the planned
empty object and validates the actual success-operation/audit references.
"""
from operation_result import EntityType
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, LedgerScope,
    ObservedWrite, Operation, ResultProof, RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode


@dataclass(frozen=True)
class MasterKind:
    model: Any
    table: str
    entity: str
    identity_field: str
    mutable: frozenset[str]
    automatic_audit: bool = False


def _kind(cmd):
    import models

    name = type(cmd).__name__
    if name.endswith("Partner"):
        if cmd.partner_type not in (EntityType.CUSTOMER.value, EntityType.SUPPLIER.value):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "伙伴类型只能是客户或供应商"})
        model = models.Customer if cmd.partner_type == "customer" else models.Supplier
        return MasterKind(model, model.__tablename__, cmd.partner_type, "partner_id",
                          frozenset({"name", "tax_id", "contact", "phone", "address", "notes"}))
    if name.endswith("Product"):
        return MasterKind(models.Product, "products", EntityType.PRODUCT.value, "product_id",
                          frozenset({"name", "sku", "category", "unit", "purchase_price_l3", "sale_price_l3",
                                     "min_stock_l3", "track_inventory_l3", "description"}), True)
    if name.endswith("BankAccount"):
        return MasterKind(models.BankAccount, "bank_accounts", "bank_account", "bank_account_id",
                          frozenset({"bank_name", "account_number", "description"}))
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "该主数据命令尚无权威类型声明"})


def _operation(cmd):
    name = type(cmd).__name__
    if name.startswith("Create"):
        return Operation.INSERT
    if name.startswith("Update"):
        return Operation.UPDATE
    if name.startswith("Delete"):
        return Operation.DELETE
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "主数据命令操作未声明"})


def _resolve(cmd, db, scope: LedgerScope):
    kind, operation = _kind(cmd), _operation(cmd)
    new = operation is Operation.INSERT
    raw_id = None if new else getattr(cmd, kind.identity_field)
    if not new and (type(raw_id) is not int or raw_id <= 0):
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
                          no_financial_effect_reason="无效目标身份不能造成任何业务写入")
    ref = None if new else RowRef(kind.table, raw_id)
    existing = None if new else db.query(kind.model).filter_by(
        id=ref.id, account_id=scope.account_id).first()
    if not new and existing is None:
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
                          no_financial_effect_reason="目标未在授权账套查得；只能原样返回404或未找到")
    if new and kind.entity == EntityType.PRODUCT.value and Decimal(str(cmd.initial_stock or 0)) != 0:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"field": "initial_stock", "details": "商品建档只允许零库存（initial_stock 必须为 0），期初库存请走正式期初命令"})
    if new and kind.entity == "bank_account":
        if cmd.data.balance is None:
            raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                                data={"field": "balance", "field_label": "银行账户建档余额"})
        if Decimal(str(cmd.data.balance)) != 0:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "银行账户建档只能从零开始；期初分配走正式业务入口"})
    fields = kind.mutable if operation is Operation.UPDATE else frozenset()
    root = WritePermit(
        "master", kind.table, operation, WriteRole.MASTER,
        row_refs=frozenset({ref}) if ref else frozenset(),
        result_slot="master" if new else None,
        fields=fields,
        expected_attrs=(("balance_l4", Decimal("0")),) if new and kind.entity == "bank_account" else (),
        min_count=0 if operation is Operation.UPDATE else 1,
        max_count=1,
    )
    permits = [root, WritePermit(
        "business_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_slots=("master",), expected_attrs=(("entity_type", kind.entity),
                                                     ("operation", "create" if new else operation.value)),
        min_count=1, max_count=1,
    )]
    if kind.automatic_audit:
        permits.append(WritePermit(
            "automatic_snapshot", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_slots=("master",), expected_attrs=(("entity_type", kind.table),
                ("action", "create" if new else operation.value)),
            min_count=0 if operation is Operation.UPDATE else 1, max_count=1,
        ))
    if operation is Operation.DELETE and kind.entity == EntityType.PRODUCT.value:
        import models
        cache = db.query(models.Inventory).filter_by(account_id=scope.account_id, product_id=ref.id).first()
        # The actual deletion handler already denies any source history or
        # nonzero/unknown cache. The permit only names that same row and exact zeros.
        if cache is not None:
            permits.append(WritePermit(
                "empty_inventory_cache", models.Inventory.__tablename__, Operation.DELETE, WriteRole.MASTER,
                row_refs=frozenset({RowRef(models.Inventory.__tablename__, cache.id)}),
                relation_slots=("master",), expected_attrs=(("quantity_l4", Decimal("0")), ("total_value_l4", Decimal("0"))), max_count=1,
            ))
    return ImpactPlan(
        type(cmd).__name__, scope, ImpactKind.MASTER_DATA, frozenset(), tuple(permits),
        frozenset({"master"}),
        no_financial_effect_reason="仅维护已授权主数据；不改历史金额、来源或会计事实，历史删除保护由原业务守卫执行",
        absent_slots=frozenset({"master"}) if operation is Operation.DELETE else frozenset(),
    )


def _read_result(cmd, db, result, scope: LedgerScope):
    kind, operation = _kind(cmd), _operation(cmd)
    if result is None or result is False:
        return ()
    row_id = getattr(cmd, kind.identity_field) if operation is Operation.DELETE else result.id
    actual = db.get(kind.model, row_id)
    ref = RowRef(kind.table, row_id)
    if operation is Operation.DELETE:
        return (ResultProof("master", ref, scope, actual is not None,
                            verified=actual is None),)
    verified = actual is not None and actual.account_id == scope.account_id
    return (ResultProof("master", ref, scope, actual is not None, verified=verified),)


def _observe(db, records, scope: LedgerScope):
    import models
    table_by_type = {"product": "products", "bank_account": "bank_accounts",
                     "customer": "customers", "supplier": "suppliers"}
    master_tables = frozenset(table_by_type.values())
    writes, violations = [], []
    for record in records:
        table, number = record.get("table"), record.get("row_id")
        operation = record.get("operation")
        if not table or type(number) is not int or number <= 0 or operation not in ("insert", "update", "delete"):
            violations.append(ImpactViolation("UNOBSERVED_WRITE", table or "", detail="unresolved DML"))
            continue
        row = RowRef(table, number)
        before, after = record.get("before", {}), record.get("after", {})
        facts = after or before
        if facts.get("account_id") != scope.account_id or (
            operation != "insert" and before.get("account_id") != scope.account_id
        ):
            violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
            continue
        related = frozenset()
        attrs = ()
        role = WriteRole.MASTER
        if table in master_tables:
            if table == "bank_accounts":
                attrs = (("balance_l4", facts.get("balance_l4")),)
        elif table == models.Inventory.__tablename__ and operation == "delete":
            target = facts.get("product_id")
            if type(target) is not int or target <= 0:
                violations.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            related = frozenset({RowRef("products", target)})
            attrs = (("quantity_l4", facts.get("quantity_l4")), ("total_value_l4", facts.get("total_value_l4")))
        elif table in ("operation_logs", "audit_logs") and operation == "insert":
            role = WriteRole.AUDIT
            kind, identity = facts.get("entity_type"), facts.get("entity_id")
            target = table_by_type.get(kind) if table == "operation_logs" else kind
            if target not in master_tables or type(identity) is not int or identity <= 0:
                violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            related = frozenset({RowRef(target, identity)})
            attrs = (("entity_type", kind), ("operation", facts.get("operation")), ("action", facts.get("action")))
        else:
            violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
        writes.append(ObservedWrite(table, row, Operation(operation), role, scope,
                                    changed_fields=record["changed_fields"], related=related, attributes=attrs))
    return tuple(writes), tuple(violations)


MASTER_DATA_IMPACT = ImpactDecl(_resolve, _read_result, _observe)
