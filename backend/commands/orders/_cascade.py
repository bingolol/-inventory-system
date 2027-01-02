"""Former cascade entry retained only as a canonical command wrapper.

All accounting effects are now actual ReverseInvoice children. The old direct
strategy handlers are intentionally removed: there is no parallel finance path.
"""
from commands.base import dispatch


def resolve_reversal(db,account_id,operator,invoice,red_invoice,reason):
    from ._invoice_reversal import ReverseInvoice
    result=dispatch(ReverseInvoice(account_id=account_id,operator=operator,original_invoice_id=invoice.id,
        red_invoice_id=red_invoice.id,reason=reason),db)
    return result["cascade"]
