"""Compatibility imports for the former combined cash command module.

Actual command registration and business policy live in the three domain
command modules and their read-only service owners. Do not add logic here.
"""
from commands.expense_commands import (
    CreateExpense as CreateExpense, CreateExpenseHandler as CreateExpenseHandler,
    UpdateExpense as UpdateExpense, UpdateExpenseHandler as UpdateExpenseHandler,
    ReverseExpense as ReverseExpense, ReverseExpenseHandler as ReverseExpenseHandler,
    ReverseExpenseSource as ReverseExpenseSource, ReverseExpenseSourceHandler as ReverseExpenseSourceHandler,
    DeleteExpense as DeleteExpense, DeleteExpenseHandler as DeleteExpenseHandler,
    EXPENSE_DUPLICATE_WINDOW_SECONDS as EXPENSE_DUPLICATE_WINDOW_SECONDS,
    validate_expense_reverse as validate_expense_reverse,
    reverse_expense_payments as reverse_expense_payments,
)
from commands.payment_commands import (
    CreatePayment as CreatePayment, CreatePaymentHandler as CreatePaymentHandler,
    ReversePayment as ReversePayment, ReversePaymentHandler as ReversePaymentHandler,
    _payment_idempotency_key as _payment_idempotency_key,
)
from commands.receipt_commands import (
    CreateReceipt as CreateReceipt, CreateReceiptHandler as CreateReceiptHandler,
    ReverseReceipt as ReverseReceipt, ReverseReceiptHandler as ReverseReceiptHandler,
    replay_receipt_calendar as replay_receipt_calendar,
    _receipt_idempotency_key as _receipt_idempotency_key,
)
from services.payment_entry import (
    AI_PAYMENT_FUNDING_CHECK as AI_PAYMENT_FUNDING_CHECK,
    prepare_payment as prepare_payment, payment_journal_facts as payment_journal_facts,
)
from services.receipt_entry import prepare_receipt as prepare_receipt
