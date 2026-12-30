"""Known code-specific public error reasons keep the original response contract."""
import pytest

from commands.impact_contract import (
    ImpactContractError, ImpactDecl, LedgerScope, PeriodTransition,
    RowRef, WorkspaceScope, WritePermit, Operation, WriteRole,
)
from errors import BusinessError, ErrorCode, ERROR_STATUS_MAP


@pytest.mark.parametrize("code, reason, expected, status", [
    (ErrorCode.INSTANCE_MISMATCH, "attempt_authority_unverified",
     "原次所属账套、恢复代或者成员身份无法核实，请只读核对原单", 409),
    (ErrorCode.LEDGER_IDENTITY_MISMATCH, "membership_changed",
     "该账套授权已改变，请重新选择并再次核对本次操作。", 409),
    (ErrorCode.PRODUCT_HAS_TRANSACTIONS, "product_history_references",
     "该商品存在库存流水、发票、退货、暂估或凭证等历史业务引用，无法删除", 409),
    (ErrorCode.PRODUCT_HAS_TRANSACTIONS, "product_inventory_unverified",
     "该商品仍有库存、库存价值或未核实的库存归属，无法删除", 409),
    (ErrorCode.INTERNAL_ERROR, "confirmation_storage_unverified", "待确认存储尚未通过迁移验证", 500),
    (ErrorCode.INTERNAL_ERROR, "backup_source_unverified", "热备份失败", 500),
    (ErrorCode.AUTH_REQUIRED, "mcp_secure_storage_unavailable",
     "当前系统没有安全的外部助手凭据存储。", 401),
    (ErrorCode.AUTH_REQUIRED, "mcp_secure_storage_failed",
     "本机未能安全保存外部助手凭据。", 401),
    (ErrorCode.AUTH_TOKEN_INVALID, "mcp_grant_invalid",
     "外部助手授权未生效或已失效，请在桌面核对。", 401),
    (ErrorCode.ACCOUNT_ACCESS_DENIED, "mcp_read_only", "外部助手仅获准读取此账套。", 403),
])
def test_registered_context_preserves_original_code_and_public_reason(code, reason, expected, status):
    detail = {"reason_code": reason, "purchase_count": 0, "sale_count": 0}
    error = BusinessError(code=code, data=detail)
    body = error.to_dict()["error"]
    assert body["code"] == code.value and ERROR_STATUS_MAP[code] == status
    assert body["message"] == expected and body["data"] == detail


def test_unknown_reason_cannot_override_a_registered_auth_message():
    error = BusinessError(code=ErrorCode.AUTH_REQUIRED, data={
        "reason_code":"unknown_caller_reason", "details":"合成任意文案，不得成为认证消息"})
    assert error.message == "未登录或登录已过期，请重新登录。"
    assert BusinessError(code=ErrorCode.AUTH_REQUIRED).message == error.message
    default_product = BusinessError(code=ErrorCode.PRODUCT_HAS_TRANSACTIONS,
                                   data={"purchase_count":3,"sale_count":2})
    assert default_product.message == "该商品存在 3 条采购记录和 2 条销售记录，无法删除"


@pytest.mark.parametrize("constructor, reason", [
    (lambda: RowRef("bank_accounts", 0), "invalid row reference"),
    (lambda: RowRef("pending_no_invoice_attempts", "invalid"), "invalid opaque control reference"),
    (lambda: PeriodTransition("2026-13", "open", "closed"), "invalid period transition"),
    (lambda: WorkspaceScope("w","i","r","u","s","member"), "missing authenticated workspace administrator"),
    (lambda: LedgerScope(1,"l","w","i","r","u","s",lifecycle_revision=0,
                         session_kind="browser",membership_generation="g"),
     "missing verified ledger lifecycle revision"),
    (lambda: WritePermit("change","bank_accounts",Operation.UPDATE,WriteRole.DERIVED,
                         row_refs=frozenset({RowRef("bank_accounts",1)})),
     "updates must declare the columns they are allowed to change"),
    (lambda: ImpactDecl(None, None, None),
     "impact declaration requires callable plan, receipt, and observation resolvers"),
])
def test_invalid_actual_effect_dto_is_a_structured_rejection(constructor, reason):
    with pytest.raises(ImpactContractError) as error:
        constructor()
    payload = error.value.to_dict()["error"]
    assert payload["code"] == "RULE_VIOLATION"
    assert payload["data"]["contract_reason"] == reason
    assert "业务实际影响契约未通过" in payload["message"]
    assert ERROR_STATUS_MAP[error.value.code] == 422
