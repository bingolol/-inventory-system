"""#243：写入链路的操作人只认调用方带来的身份，取不到即拒。

钉住的口径（docs/架构/单一真相源原则.md §2.9）：空不是 0，缺值不顶替。
`user` / `system` 这类默认值在审计里伪装成一个真实操作人，事后无法区分
「谁做的」和「没人说谁做的」，所以每一处兜底都要有用例钉住它已经没了。
"""
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

import handlers
import models
from account_dep import get_operator
from errors import BusinessError, ErrorCode
from middleware.confirm_middleware import _should_confirm
from schemas import OperationLogOut
from utils.audit import _ctx, _write_via_conn, set_audit_context


class _ClosingSession:
    def close(self):
        pass


# ── 入口：account_dep.get_operator ──────────────────────────

def test_no_header_no_token_is_rejected_not_named_user():
    """既没有 Bearer 也没有 X-Operator → 拒，不返回 'user'。"""
    with pytest.raises(BusinessError) as exc:
        get_operator(x_operator=None, authorization="")
    assert exc.value.code is ErrorCode.OPERATOR_NOT_IDENTIFIED


def test_empty_operator_header_is_not_an_identity():
    """空串头是「没填」，不是身份；也不许折成默认操作人。"""
    with pytest.raises(BusinessError):
        get_operator(x_operator="", authorization="")


def test_declared_channel_identities_pass_through():
    """调用方显式声明的身份原样使用，不改写、不折叠成同一个标签。"""
    assert get_operator(x_operator="ai", authorization="") == "ai"
    assert get_operator(x_operator="user", authorization="") == "user"
    assert get_operator(x_operator="migrate_222104", authorization="") == "migrate_222104"


def test_bearer_token_yields_the_real_account_name(monkeypatch):
    """有效登录态优先：操作人是账号名，不是通道标签。

    get_operator 在函数体内 import，所以补丁打在来源模块上。
    """
    monkeypatch.setattr("dependencies.get_user_from_token",
                        lambda token, db: SimpleNamespace(username="admin"))
    monkeypatch.setattr("database.SessionLocal", _ClosingSession)
    assert get_operator(x_operator="user", authorization="Bearer whatever") == "admin"


# ── 事件层：handlers._emit_log ─────────────────────────────

def test_emit_log_without_operator_raises(db):
    """事件里没带操作人 → 整笔写入拒掉，不许落一条 'user' 的日志。"""
    with pytest.raises(BusinessError) as exc:
        handlers._emit_log(None, "create", "sale_order", "销售单创建",
                           db=db, account_id=1, entity_id=1)
    assert exc.value.code is ErrorCode.OPERATOR_NOT_IDENTIFIED
    assert db.query(models.OperationLog).count() == 0


def test_emit_log_with_operator_writes_that_operator(db):
    """操作人原样入库：来自调用方，不来自任何默认值。"""
    handlers._emit_log(None, "create", "sale_order", "销售单创建",
                       db=db, account_id=1, entity_id=1, operator="admin")
    assert db.query(models.OperationLog).one().operator == "admin"


# ── 审计快照层：utils.audit ────────────────────────────────

def test_audit_context_without_operator_is_rejected(db):
    """审计上下文缺操作人 → 拒；旧代码在这里兜 'system'。"""
    with pytest.raises(BusinessError) as exc:
        set_audit_context(db, account_id=1, operator=None)
    assert exc.value.code is ErrorCode.OPERATOR_NOT_IDENTIFIED
    assert "audit" not in db.info


def test_missing_audit_context_reads_as_unregistered_not_system(db):
    """从没设置过审计上下文时，operator 是空值而不是 'system'。"""
    assert _ctx(db) == {"account_id": None, "operator": None}


def test_audit_row_persists_null_operator(db):
    """落库层同样不许补 'system'：列默认值已撤，NULL 才是「未登记」。"""
    _write_via_conn(db.connection(), db, "create", "products", 1,
                    after={"id": 1, "account_id": 1})
    row = db.execute(select(models.AuditLog)).scalar_one()
    assert row.operator is None


# ── 二次确认判定：不再靠缺省 header 猜身份 ───────────────────

def test_unregistered_operator_does_not_take_the_ai_branch():
    """缺 header（None）与显式 ai 走不同分支；None 也不并被当成 'user' 这个身份。"""
    assert _should_confirm("DELETE", "/api/products/1", None) is False
    assert _should_confirm("DELETE", "/api/products/1", "ai") is True
    assert _should_confirm("DELETE", "/api/products/1", "user") is False


# ── 读出/展示层：空值不折成具体操作人 ─────────────────────────

def test_operation_log_out_keeps_operator_empty_as_empty():
    """API 读出侧不许把空操作人渲染成 'user'（旧 schema 默认值）。"""
    out = OperationLogOut(id=1, operation="create", entity_type="product", entity_id=1,
                          detail="建商品", operator=None,
                          created_at=datetime(2026, 11, 4))
    assert out.operator is None
