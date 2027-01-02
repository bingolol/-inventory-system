"""Single idempotent registration seam for every business command host."""


def initialize_business_runtime() -> None:
    """Install the canonical command registry, event listeners and bus middleware.

    This composition root explicitly imports every business command owner.
    Static imports keep frozen-package discovery working. HTTP routers and MCP
    tools are consumers, never prerequisites for completing the registry.
    Module imports register the existing listeners exactly once per process;
    EventBus middleware registration is independently idempotent and ordered.
    No database, authentication, or transaction state is initialized here.
    """
    from . import (  # noqa: F401
        account_authority_commands,
        account_commands,
        attempt_commands,
        bank_commands,
        bank_reconcile,
        business_fact_commands,
        business_todo_commands,
        expense_commands,
        payment_commands,
        receipt_commands,
        finance_commands,
        fixed_asset_commands,
        intake_business_commands,
        intake_commands,
        month_end,
        partner_commands,
        personal_advance_commands,
        personal_commands,
        product_commands,
        project_commands,
        project_transfer_commands,
        qualification_commands,
        receivable_reconciliation_commands,
        recurring_plan_commands,
        report_contract_commands,
        report_evidence_commands,
        report_version_commands,
        tax_declaration_commands,
        tax_evidence_commands,
        tax_payment_registration_commands,
        taxpayer_commands,
    )
    from .orders import (  # noqa: F401
        _invoice,
        _invoice_reversal,
        _no_invoice,
        _no_invoice_receipt,
        _no_invoice_sale,
        _order,
    )
    import handlers  # noqa: F401 canonical event subscriptions including order audit
    from middleware import register_middleware

    register_middleware()
