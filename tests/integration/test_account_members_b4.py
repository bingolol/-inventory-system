"""B4 成员授权：三接口、两类审计事件、最后一个账本/最后一个管理员自锁保护。"""
import json
import uuid

import database
import models
from main import app
from services import auth_audit
from test_support.auth import ensure_test_user, issue_test_token
from test_support.http_client import IsolatedTestClient


def _make_account(db, prefix="b4"):
    database.set_maintenance_mode(True)
    try:
        account = models.Account(
            name="B4 测试账本", type="company",
            code=f"{prefix}-{uuid.uuid4().hex[:8]}",
            taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
        db.add(account)
        db.commit()
        db.refresh(account)
    finally:
        database.set_maintenance_mode(False)
    return account


def _member_headers(db, user):
    return {"Authorization": f"Bearer {issue_test_token(db, user)}",
            "X-Operator": "user"}


def _audit_count(db, event_type, account_id, user_id):
    rows = db.query(models.AuthAuditLog).filter(
        models.AuthAuditLog.event_type == event_type,
        models.AuthAuditLog.account_id == account_id).all()
    return sum(1 for row in rows
               if json.loads(row.detail or "{}").get("user_id") == user_id)


def _set_active(db, user_id, active):
    database.set_maintenance_mode(True)
    try:
        user = db.query(models.User).filter(models.User.id == user_id).one()
        user.is_active = active
        db.commit()
    finally:
        database.set_maintenance_mode(False)


class TestAccountMembersB4:
    def test_non_admin_gets_admin_required_on_all_three(self, client, db):
        member = ensure_test_user(db, username="b4-plain", password="b4-pass-1",
                                  role="user")
        headers = _member_headers(db, member)
        account_id = member.account_id

        listed = client.get(f"/api/accounts/{account_id}/members", headers=headers)
        granted = client.post(f"/api/accounts/{account_id}/members",
                              json={"user_id": member.id}, headers=headers)
        revoked = client.delete(
            f"/api/accounts/{account_id}/members/{member.id}", headers=headers)
        for resp in (listed, granted, revoked):
            assert resp.status_code == 403, resp.text
            assert resp.json()["error"]["code"] == "ADMIN_REQUIRED"

    def test_list_members_returns_contract_fields(self, client, db):
        member = ensure_test_user(db, username="b4-listed", password="b4-pass-1",
                                  role="user")
        resp = client.get(f"/api/accounts/{member.account_id}/members")
        assert resp.status_code == 200, resp.text
        row = next(item for item in resp.json() if item["user_id"] == member.id)
        assert row["username"] == member.username
        assert row["role"] == "user"
        assert "granted_by" in row
        assert "created_at" in row

    def test_grant_is_idempotent_and_audited_once(self, client, db):
        member = ensure_test_user(db, username="b4-grant", password="b4-pass-1",
                                  role="user")
        target = _make_account(db, "grant")

        first = client.post(f"/api/accounts/{target.id}/members",
                            json={"user_id": member.id})
        second = client.post(f"/api/accounts/{target.id}/members",
                             json={"user_id": member.id})
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert first.json()["user_id"] == member.id
        memberships = db.query(models.UserAccount).filter(
            models.UserAccount.account_id == target.id,
            models.UserAccount.user_id == member.id).count()
        assert memberships == 1
        assert _audit_count(db, auth_audit.ACCOUNT_GRANTED, target.id, member.id) == 1

        row = db.query(models.AuthAuditLog).filter(
            models.AuthAuditLog.event_type == auth_audit.ACCOUNT_GRANTED,
            models.AuthAuditLog.account_id == target.id).order_by(
            models.AuthAuditLog.id.desc()).first()
        detail = json.loads(row.detail)
        assert detail["user_id"] == member.id
        assert detail["username"] == member.username
        assert detail["granted_by"] == "test-admin"
        assert row.actor_username == "test-admin"
        assert row.success is True

    def test_revoke_non_default_audited_and_blocks_that_account(self, client, db):
        member = ensure_test_user(db, username="b4-revoke", password="b4-pass-1",
                                  role="user")
        target = _make_account(db, "revoke")
        assert client.post(f"/api/accounts/{target.id}/members",
                           json={"user_id": member.id}).status_code == 200

        resp = client.delete(f"/api/accounts/{target.id}/members/{member.id}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["default_account_moved"] is False
        assert _audit_count(db, auth_audit.ACCOUNT_REVOKED, target.id, member.id) == 1

        row = db.query(models.AuthAuditLog).filter(
            models.AuthAuditLog.event_type == auth_audit.ACCOUNT_REVOKED,
            models.AuthAuditLog.account_id == target.id).order_by(
            models.AuthAuditLog.id.desc()).first()
        detail = json.loads(row.detail)
        assert detail["user_id"] == member.id
        assert detail["default_account_moved"] is False

        token = issue_test_token(db, member)
        with IsolatedTestClient(app, token_provider=False) as raw:
            blocked = raw.get("/api/products", headers={
                "Authorization": f"Bearer {token}",
                "X-Account-ID": str(target.id)})
            allowed = raw.get("/api/products", headers={
                "Authorization": f"Bearer {token}",
                "X-Account-ID": str(member.account_id)})
        assert blocked.status_code == 403, blocked.text
        assert blocked.json()["error"]["code"] == "ACCOUNT_ACCESS_DENIED"
        assert allowed.status_code == 200, allowed.text

    def test_last_membership_is_protected(self, client, db):
        member = ensure_test_user(db, username="b4-last", password="b4-pass-1",
                                  role="user")
        count = db.query(models.UserAccount).filter(
            models.UserAccount.user_id == member.id).count()
        assert count == 1
        resp = client.delete(
            f"/api/accounts/{member.account_id}/members/{member.id}")
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "ACCOUNT_LAST_MEMBERSHIP_PROTECTED"

    def test_last_active_admin_is_protected(self, client, db):
        solo = ensure_test_user(db, username="b4-solo-admin", password="b4-pass-1",
                                role="admin")
        extra = _make_account(db, "solo")
        headers = _member_headers(db, solo)
        granted = client.post(f"/api/accounts/{extra.id}/members",
                              json={"user_id": solo.id}, headers=headers)
        assert granted.status_code == 200, granted.text

        others = db.query(models.User).filter(
            models.User.role == "admin", models.User.id != solo.id).all()
        try:
            for other in others:
                _set_active(db, other.id, False)
            resp = client.delete(
                f"/api/accounts/{extra.id}/members/{solo.id}", headers=headers)
            assert resp.status_code == 409, resp.text
            assert resp.json()["error"]["code"] == "AUTH_LAST_ADMIN_PROTECTED"
        finally:
            for other in others:
                _set_active(db, other.id, True)

    def test_revoke_default_account_keeps_other_books_in_same_login(self, client, db):
        member = ensure_test_user(db, username="b4-default", password="b4-pass-1",
                                  role="user")
        second = _make_account(db, "default")
        assert client.post(f"/api/accounts/{second.id}/members",
                           json={"user_id": member.id}).status_code == 200

        old_token = issue_test_token(db, member)
        original_account_id = member.account_id
        resp = client.delete(
            f"/api/accounts/{member.account_id}/members/{member.id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["default_account_moved"] is True
        assert body["new_default_account_id"] == second.id

        audit = db.query(models.AuthAuditLog).filter(
            models.AuthAuditLog.event_type == auth_audit.ACCOUNT_REVOKED,
            models.AuthAuditLog.account_id == original_account_id).order_by(
            models.AuthAuditLog.id.desc()).first()
        detail = json.loads(audit.detail)
        assert audit.actor_username == "test-admin"
        assert detail["default_account_moved"] is True
        assert detail["new_default_account_id"] == second.id

        db.expire_all()
        refreshed = db.query(models.User).filter(models.User.id == member.id).one()
        assert refreshed.account_id == second.id

        original = db.get(models.Account, original_account_id)
        with IsolatedTestClient(app, token_provider=False) as raw:
            blocked = raw.get("/api/products", headers={"Authorization": f"Bearer {old_token}",
                "X-Account-ID": str(original_account_id), "X-Ledger-UID": original.ledger_uid})
            retained = raw.get("/api/products", headers={"Authorization": f"Bearer {old_token}",
                "X-Account-ID": str(second.id), "X-Ledger-UID": second.ledger_uid})
        assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "ACCOUNT_ACCESS_DENIED"
        assert retained.status_code == 200, retained.text

    def test_not_found_paths_use_envelope(self, client, db):
        member = ensure_test_user(db, username="b4-404", password="b4-pass-1",
                                  role="user")
        missing_account = client.get("/api/accounts/999999/members")
        # 只有代际核实后的请求可以查成员；数字路径不能被当成当前账本。
        assert missing_account.status_code == 409
        assert missing_account.json()["error"]["code"] == "LEDGER_IDENTITY_MISMATCH"

        missing_user = client.post(
            f"/api/accounts/{member.account_id}/members", json={"user_id": 999999})
        assert missing_user.status_code == 404
        assert missing_user.json()["error"]["code"] == "AUTH_USER_NOT_FOUND"

        # 成员不属于该账本：用另一个账本发起撤销，避免落到“最后一个账本”守卫。
        other = ensure_test_user(db, username="b4-not-member", password="b4-pass-1",
                                 role="user")
        untouched = _make_account(db, "not-member")
        missing_member = client.delete(
            f"/api/accounts/{untouched.id}/members/{other.id}")
        assert missing_member.status_code == 404
        assert missing_member.json()["error"]["code"] == "ACCOUNT_MEMBER_NOT_FOUND"
