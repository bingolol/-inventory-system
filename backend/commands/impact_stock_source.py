"""Shared physical outbound observation for exact business source/product and cache."""
from decimal import Decimal

import models
from commands.impact_journal import journal_day
from commands.impact_contract import (
    ImpactViolation, ObservedWrite, Operation, RowRef, WritePermit, WriteRole,
)


def outbound_permits(db, scope, product, quantity, *, move_date, source_type, source_slot, stock_slot):
    """Use the InventoryEngine's own prepare result; never rederive moving-average cost."""
    from engine_inventory import InventoryEngine
    inv, unit_cost, out_qty, out_cost, book_value, remaining_qty, basis = InventoryEngine(db).prepare_outbound_cost(
        scope.account_id, product, quantity, move_date=move_date)
    product_ref=RowRef("products",product.id)
    permits=[
        WritePermit("stock_outbound","stock_moves",Operation.INSERT,WriteRole.FACT,
            result_slot=stock_slot,relation_refs=frozenset({product_ref}),relation_slots=(source_slot,),
            expected_attrs=(("source_type",source_type),("quantity_l1",-out_qty),
                ("unit_cost_l2",unit_cost),("total_cost_l2",out_cost)),min_count=1,max_count=1),
        WritePermit("inventory_cache","inventory",Operation.UPDATE,WriteRole.DERIVED,
            row_refs=frozenset({RowRef("inventory",inv.id)}),relation_refs=frozenset({product_ref}),
            relation_slots=(stock_slot,),fields=frozenset({"quantity_l4","total_value_l4","average_cost_l4","last_updated"}),
            expected_attrs=(("quantity_l4",remaining_qty),
                ("total_value_l4",book_value-out_cost),("average_cost_l4",Decimal("0") if remaining_qty==0 else Decimal(basis["average_cost"]) if basis else unit_cost)),
            min_count=1,max_count=1)]
    return permits,out_cost


def observe_outbound(db,records,scope,*,source_type,source_model):
    writes,failures=[],[]
    src_table=source_model.__tablename__
    stocks=[r for r in records if r.get("table")=="stock_moves" and r.get("operation")=="insert"]
    for record in records:
        table,identity,operation=record.get("table"),record.get("row_id"),record.get("operation")
        if table not in ("stock_moves","inventory") or type(identity) is not int or identity<=0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        ref=RowRef(table,identity);before,after=record.get("before",{}),record.get("after",{});facts=after or before
        if facts.get("account_id")!=scope.account_id or (operation!="insert" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=facts.get("product_id")).first()
        if product is None:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        related={RowRef("products",product.id)}
        if table=="stock_moves" and operation=="insert":
            source=db.query(source_model).filter_by(account_id=scope.account_id,id=facts.get("source_id")).first()
            if source is None or facts.get("source_type")!=source_type:
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
            related.add(RowRef(src_table,source.id))
            attrs=(("source_type",source_type),)+tuple((k,Decimal(str(facts[k]))) for k in
                ("quantity_l1","unit_cost_l2","total_cost_l2"))
            day=journal_day(facts["move_date_l1"]);role=WriteRole.FACT
        elif table=="inventory" and operation=="update":
            matches=[r for r in stocks if r.get("after",{}).get("product_id")==product.id and
                r.get("after",{}).get("account_id")==scope.account_id and
                r.get("after",{}).get("source_type")==source_type]
            if len(matches)!=1:
                failures.append(ImpactViolation("UNOBSERVED_WRITE",table,ref));continue
            stock=matches[0]
            related.add(RowRef("stock_moves",stock["row_id"]));day=journal_day(stock["after"]["move_date_l1"])
            role=WriteRole.DERIVED
            attrs=tuple((k,Decimal(str(facts[k]))) for k in ("quantity_l4","total_value_l4","average_cost_l4"))
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(operation),role,scope,frozenset({day}),
            record["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(failures)
