"""Stock fixtures use a real, classified purchase, never an invented gain."""
from decimal import Decimal

from models import Inventory, PurchaseOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.factories import ensure_test_product
from tests.integration.test_ledger_identity import _default
from services.general_ledger_identity import get_existing_ledger_id


def test_default_product_stock_has_real_purchase_and_balanced_voucher(client, db):
    book = _default(client)
    aid = book["id"]
    pid = ensure_test_product(aid, min_stock=5)
    db.expire_all()
    stock = db.query(Inventory).filter_by(account_id=aid, product_id=pid).one()
    assert (stock.quantity_l4, stock.total_value_l4) == (5, Decimal("50.00"))
    movement = db.query(StockMove).filter_by(account_id=aid, product_id=pid).one()
    assert movement.source_type == "purchase_order" and movement.quantity_l1 == 5
    order = db.query(PurchaseOrder).filter_by(account_id=aid, id=movement.source_id).one()
    assert order.inventory_account_code_l3 == "1405"
    ledger = get_existing_ledger_id(db, aid)
    move = db.query(AccountMove).filter_by(
        ledger_id=ledger, source_type="purchase_order", source_id=order.id, is_reversal=False,
    ).one()
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    assert {a.code: (l.debit_l2, l.credit_l2) for l, a in rows} == {
        "1405": (Decimal("50.00"), Decimal("0")),
        "2202": (Decimal("0"), Decimal("50.00")),
    }
    assert ensure_test_product(aid, min_stock=5) == pid
    assert db.query(StockMove).filter_by(account_id=aid, product_id=pid).count() == 1
