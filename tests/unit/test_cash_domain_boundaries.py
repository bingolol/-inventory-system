"""The former combined module is an alias, not a second command authority."""

from hashlib import sha256

from commands import cash_commands, expense_commands, idempotency, payment_commands, receipt_commands
from commands.base import get_registered_commands
from commands.runtime import initialize_business_runtime
from domain import idempotency_keys
from schemas.payment import PaymentCreate
from schemas.receipt import ReceiptCreate
from services import payment_entry, receipt_entry


def test_cash_commands_are_registered_once_by_the_actual_domain_owner():
    initialize_business_runtime()
    registered = get_registered_commands()
    for owner, names in (
        (expense_commands, ("CreateExpense", "UpdateExpense", "ReverseExpense", "ReverseExpenseSource", "DeleteExpense")),
        (payment_commands, ("CreatePayment", "ReversePayment")),
        (receipt_commands, ("CreateReceipt", "ReverseReceipt")),
    ):
        for name in names:
            command = getattr(owner, name)
            handler = getattr(owner, name + "Handler")
            assert getattr(cash_commands, name) is command
            assert getattr(cash_commands, name + "Handler") is handler
            assert command.__module__ == handler.__module__ == owner.__name__
            assert registered[command] is handler
            assert sum(cls.__name__ == name for cls in registered) == 1
    initialize_business_runtime()
    assert get_registered_commands() == registered


def test_cash_preparation_and_idempotency_have_one_actual_owner():
    assert cash_commands.prepare_payment is payment_commands.prepare_payment is payment_entry.prepare_payment
    assert cash_commands.payment_journal_facts is payment_commands.payment_journal_facts is payment_entry.payment_journal_facts
    assert cash_commands.prepare_receipt is receipt_commands.prepare_receipt is receipt_entry.prepare_receipt
    assert idempotency.explicit_key is idempotency_keys.explicit_key
    assert idempotency.fingerprint is idempotency_keys.fingerprint

    payment = PaymentCreate(payment_type="expense", related_entity_type="expense",
                            related_entity_id=7, amount="12.34", withholding_tax_amount=0,
                            payment_method="company", payment_date="2026-06-01", bank_account_id=9)
    receipt = ReceiptCreate(sale_order_id=7, amount="12.34", receipt_method="company",
                            receipt_date="2026-06-01", bank_account_id=9)

    # Exact old wire-compatible automatically derived keys, not a second
    # implementation of the production function. Different domains cannot collide.
    payment_raw = b"expense|expense|7|2026-06-01|12.34|0.00|company||9||"
    receipt_raw = b"sale|sale_order|7|2026-06-01|12.34|company|9"
    assert payment_commands._payment_idempotency_key(payment) == "auto:payment:" + sha256(payment_raw).hexdigest()
    assert receipt_commands._receipt_idempotency_key(receipt) == "auto:receipt:" + sha256(receipt_raw).hexdigest()
    assert cash_commands._payment_idempotency_key(payment.model_copy(update={"idempotency_key": "same"})) == "key:same"
    assert cash_commands._receipt_idempotency_key(receipt.model_copy(update={"idempotency_key": "same"})) == "key:same"


def test_cash_preparation_services_do_not_depend_on_command_owners():
    """Preparation may be consumed by handlers and preflight without importing commands."""
    import ast
    import inspect

    for module in (payment_entry, receipt_entry):
        tree = ast.parse(inspect.getsource(module))
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
        assert not any(name == "commands" or name.startswith("commands.") for name in imports)


def test_order_batch_reversal_depends_on_formal_child_commands_not_the_reverse_direction():
    import ast
    import inspect

    from commands import reversal_ops
    from commands.orders import _cash_cancel, _event_handlers, _lifecycle

    tree = ast.parse(inspect.getsource(reversal_ops))
    dependencies = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            dependencies.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "single-source reversal must not import sibling command owners"
            if node.module:
                dependencies.append(node.module)
    assert not any(name == "commands" or name.startswith("commands.") for name in dependencies)
    assert not hasattr(reversal_ops, "reverse_receipts")
    assert not hasattr(reversal_ops, "reverse_payments")
    assert _lifecycle.apply_order_cancel_cash is _cash_cancel.apply_order_cancel_cash
    assert _event_handlers.reverse_receipts is _cash_cancel.reverse_receipts
    assert _event_handlers.reverse_payments is _cash_cancel.reverse_payments
    assert payment_commands.reverse_single_payment is reversal_ops.reverse_single_payment
    assert receipt_commands.reverse_single_receipt is reversal_ops.reverse_single_receipt
