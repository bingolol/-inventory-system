"""A same-ledger, actually posted voucher selection; never an authorization or posting API.

The caller must resolve its real authorized general ledger and retain all
business-source, reversal and date predicates. This one shared base selection
prevents accidentally using a draft or another ledger in evidence reads.
"""
from sqlalchemy import select

from enums import AccountMoveState
from errors import BusinessError, ErrorCode
from models_finance import AccountMove


def posted_voucher_selection(ledger_id: int, *, ids_only: bool = False):
    """Return a fresh mapped SQLAlchemy Select, not a mutable Session query."""
    if type(ledger_id) is not int or ledger_id <= 0:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "ledger_id", "field_label": "已核实的真实总账"})
    if ids_only:
        return select(AccountMove.id).filter_by(ledger_id=ledger_id, state=AccountMoveState.POSTED)
    return select(AccountMove).filter_by(ledger_id=ledger_id, state=AccountMoveState.POSTED)
