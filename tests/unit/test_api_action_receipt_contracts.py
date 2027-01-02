"""Check actual route models and fail closed when successful action evidence is absent."""
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
import pytest

from main import app
from operation_result import OperationResult, EntityType, OperationType
from schemas.action_receipts import (
    AccountMemberRevocationOut, AccountRetirementOut, OpeningBankBindingOut,
    ReconciliationFeeConfirmationOut, PairingApprovedOut, InventoryApprovalOut,
    TaxpayerIdentityConfirmationOut, TaxpayerIdentityCorrectionOut,
    ReconciliationRevisionOut, ImageRetirementOut, InventoryReversalOut,
    OpeningBalanceReadOut, PairingCreatedOut, PairingGrantListOut, TemplatePreviewOut,
)
from schemas.attachment import ImageAttachmentDescriptor
from schemas import OperationResultOut
from routers.business_attempts import BusinessAttemptWriteOut, BusinessAttemptResolvedOut
from test_support.fastapi_routes import iter_http_routes


def test_action_models_are_the_actual_registered_routes():
    routes = {(method, path): route for path, methods, route in iter_http_routes(app)
              for method in methods}
    expected = {
        ("DELETE", "/api/accounts/{account_id}"): AccountRetirementOut,
        ("DELETE", "/api/accounts/{account_id}/members/{user_id}"): AccountMemberRevocationOut,
        ("DELETE", "/api/upload/image"): ImageRetirementOut,
        ("GET", "/api/opening-balances/{opening_balance_id}"): OpeningBalanceReadOut,
        ("POST", "/api/accounts/{account_id}/taxpayer-identities/{record_id}/confirm"): TaxpayerIdentityConfirmationOut,
        ("POST", "/api/accounts/{account_id}/taxpayer-identities/{record_id}/correction"): TaxpayerIdentityCorrectionOut,
        ("POST", "/api/attachments/images/{image_id}/bind"): ImageAttachmentDescriptor,
        ("POST", "/api/bank/reconciliation/{rec_id}/items/{item_id}/confirm-fee"): ReconciliationFeeConfirmationOut,
        ("POST", "/api/bank/reconciliation/{rec_id}/revise"): ReconciliationRevisionOut,
        ("POST", "/api/expenses/{expense_id}/reverse"): OperationResultOut,
        ("POST", "/api/export/cwbb-xqykjzz/preview"): TemplatePreviewOut,
        ("POST", "/api/inventory/{product_id}/adjustments/{adj_id}/reverse"): InventoryReversalOut,
        ("POST", "/api/inventory/{product_id}/approve"): InventoryApprovalOut,
        ("GET", "/api/mcp-access"): PairingGrantListOut,
        ("POST", "/api/mcp-access"): PairingCreatedOut,
        ("POST", "/api/mcp-access/{pairing_id}/approve"): PairingApprovedOut,
        ("POST", "/api/opening-balances/{opening_balance_id}/bind-banks"): OpeningBankBindingOut,
        ("POST", "/api/upload/image"): ImageAttachmentDescriptor,
    }
    for endpoint, model in expected.items():
        assert routes[endpoint].response_model is model
    # Reuse one exact command-result schema at both public route families;
    # neither path can silently lose its return model.
    for prefix, identity in (
        ("/api/business-attempts", "/{entry}"),
        ("/api/sales/no-invoice/attempt", ""),
        ("/api/purchases/no-invoice/attempt", ""),
    ):
        actual = prefix + identity
        assert routes[("POST", actual)].response_model is BusinessAttemptWriteOut
        assert routes[("POST", actual + "/{attempt_id}/execute")].response_model is BusinessAttemptWriteOut
        assert routes[("DELETE", actual + "/{attempt_id}")].response_model is BusinessAttemptResolvedOut
    # Legacy direct POST endpoints still exist; only observed UI calls determine
    # the frontend scanner's exact unresolved set.
    assert ("POST", "/api/sales/no-invoice") in routes
    assert ("POST", "/api/purchases/no-invoice") in routes


@pytest.mark.parametrize("model,result", [
    (AccountRetirementOut, {"account_id": 12, "message": "空账已注销", "retired": True}),
    (AccountMemberRevocationOut, {"account_id": 12, "user_id": 41, "username": "virtual",
        "default_account_moved": True, "new_default_account_id": None}),
    (OpeningBankBindingOut, {"opening_id": 14, "bank_allocation_status": "allocated",
        "bank_items": [{"bank_account_id": 7, "amount": "12.30", "allocation_id": 5}],
        "idempotent_replay": False, "opening_reversed": False}),
    (ReconciliationFeeConfirmationOut, {"id": 6, "item_id": 9, "statement_line_id": 10,
        "fee_kind": "bank_fee", "idempotent_replay": False}),
    (PairingApprovedOut, {"pairing_id": "fixture", "account_id": 42, "ledger_uid": "fixture-ledger",
        "client_name": "virtual", "access": "read", "status": "approved", "launch_config": None}),
    (InventoryApprovalOut, {"message": "完成", "product_id": 6, "adj_id": 7,
        "move_id": 12, "move_type": "inventory_gain_approved", "direction": "gain", "amount": "12.30"}),
    (BusinessAttemptWriteOut, {"created": True, "replay": False, "attempt": {
        "attempt_id": "fixture", "entry": "sale", "scope_state": "same",
        "requires_reauthorization": False, "review_fingerprint": None,
        "original_facts_available": True, "state": "reserved", "review": {"unknown_source": None}}}),
    (BusinessAttemptResolvedOut, {"resolved": True, "attempt_id": "fixture"}),
])
def test_exact_receipts_preserve_values_and_reject_absent_or_extra_facts(model, result):
    # No injected defaults or discarded unexpected fields; every root fact is required.
    assert jsonable_encoder(model.model_validate(result), exclude_unset=True) == result
    for key in result:
        with pytest.raises(ValidationError):
            model.model_validate({k: value for k, value in result.items() if k != key})
    with pytest.raises(ValidationError):
        model.model_validate({**result, "unreviewed_extra": True})


def test_inventory_and_expense_readback_wire_contracts():
    from schemas.inventory_adjustment import InventoryAdjustmentReadOut
    assert issubclass(InventoryReversalOut, InventoryAdjustmentReadOut)
    # Existing common envelope does not synthesize an idempotent marker for a
    # normal reversal; the real command controls it.
    actual = OperationResult(
        operation=OperationType.UPDATE, entity_type=EntityType.EXPENSE,
        entity_id=12, summary="虚构费用冲红", changes={}, ai_hint="",
        data={"expense_id": 12, "is_reversed": True}, success=True,
    ).to_dict()
    assert jsonable_encoder(OperationResultOut.model_validate(actual), by_alias=True,
                            exclude_unset=True) == actual
