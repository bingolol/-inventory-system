"""B3 认证审计：事件落库、脱敏、事务语义与查询权限。"""
import json
import uuid

import pytest

import database
import models
from main import app
from services import auth_audit
from test_support.auth import ensure_test_user, issue_test_token
from test_support.http_client import IsolatedTestClient

BOOTSTRAP_BODY = {"taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"}


def _latest(db, event_type, username=None):
    query = db.query(models.AuthAuditLog).filter(
        models.AuthAuditLog.event_type == event_type)
    if username is not None:
        query = query.filter(models.AuthAuditLog.actor_username == username)
    return query.order_by(models.AuthAuditLog.id.desc()).first()


def _admin_headers(db):
    admin = ensure_test_user(db)
    return {"Authorization": f"Bearer {issue_test_token(db, admin)}"}


def _make_account(db, code_prefix="audit"):
    database.set_maintenance_mode(True)
    try:
        account = models.Account(
            name="审计测试账本", type="company",
            code=f"{code_prefix}-{uuid.uuid4().hex[:8]}",
            taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
        db.add(account)
        db.commit()
        db.refresh(account)
    finally:
        database.set_maintenance_mode(False)
    return account


class TestAuthAudit:
    def test_wrong_password_records_failure_without_password(self, client, db):
        user = ensure_test_user(db, username="audit-wrong", password="audit-pass-1",
                                role="user")
        resp = client.post("/api/auth/login", json={
            "username": user.username, "password": "wrong-pass-9"})
        assert resp.status_code == 401, resp.text

        row = _latest(db, auth_audit.LOGIN_FAILURE, username=user.username)
        assert row is not None
        assert row.success is False
        assert "wrong-pass-9" not in (row.detail or "")
        detail = json.loads(row.detail)
        assert detail["username"] == user.username

    def test_lockout_records_failure_and_locked_committed(self, client, db):
        user = ensure_test_user(db, username="audit-lock", password="audit-pass-1",
                                role="user")
        last = None
        for _ in range(5):
            last = client.post("/api/auth/login", json={
                "username": user.username, "password": "wrong-pass-9"})
        assert last.status_code == 429, last.text
        assert last.json()["error"]["code"] == "AUTH_ACCOUNT_LOCKED"

        db.expire_all()
        failures = db.query(models.AuthAuditLog).filter(
            models.AuthAuditLog.event_type == auth_audit.LOGIN_FAILURE,
            models.AuthAuditLog.actor_username == user.username).count()
        assert failures >= 5
        locked = _latest(db, auth_audit.LOGIN_LOCKED, username=user.username)
        assert locked is not None
        assert "locked_until" in json.loads(locked.detail)

    def test_successful_login_records_success_with_token(self, client, db):
        user = ensure_test_user(db, username="audit-ok", password="audit-pass-1",
                                role="user")
        resp = client.post("/api/auth/login", json={
            "username": user.username, "password": "audit-pass-1"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["access_token"]

        row = _latest(db, auth_audit.LOGIN_SUCCESS, username=user.username)
        assert row is not None
        assert row.success is True
        tokens = db.query(models.UserToken).filter(
            models.UserToken.user_id == user.id).count()
        assert tokens >= 1

    def test_create_and_reset_record_events_without_temporary_password(self, client, db):
        username = f"audit-new-{uuid.uuid4().hex[:6]}"
        headers = _admin_headers(db)
        created = client.post("/api/auth/users", json={
            "username": username, "password": "audit-pass-1"}, headers=headers)
        assert created.status_code == 200, created.text
        row = _latest(db, auth_audit.USER_CREATED, username="test-admin")
        assert row is not None
        assert username in (row.detail or "")

        target = db.query(models.User).filter(models.User.username == username).one()
        reset = client.post(f"/api/auth/users/{target.id}/reset-password", json={},
                            headers=headers)
        assert reset.status_code == 200, reset.text
        temporary = reset.json()["temporary_password"]
        row = _latest(db, auth_audit.PASSWORD_RESET, username="test-admin")
        assert row is not None
        assert temporary not in (row.detail or "")

    def test_audit_query_is_admin_only_and_filterable(self, client, db):
        member = ensure_test_user(db, username="audit-member", password="audit-pass-1",
                                  role="user")
        token = issue_test_token(db, member)
        denied = client.get("/api/auth/audit-logs",
                            headers={"Authorization": f"Bearer {token}"})
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "AUTH_USER_MANAGE_FORBIDDEN"

        resp = client.get("/api/auth/audit-logs",
                          params={"event_type": auth_audit.LOGIN_SUCCESS,
                                  "page_size": 5},
                          headers=_admin_headers(db))
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["page"] == 1
        assert payload["page_size"] == 5
        assert payload["total"] >= 0
        assert all(item["event_type"] == auth_audit.LOGIN_SUCCESS
                   for item in payload["items"])

    def test_guard_denial_is_audited_and_does_not_500(self, db):
        member = ensure_test_user(db, username="audit-denied", password="audit-pass-1",
                                  role="user")
        other = _make_account(db)
        token = issue_test_token(db, member)
        with IsolatedTestClient(app, token_provider=False) as raw:
            resp = raw.get("/api/products", headers={
                "Authorization": f"Bearer {token}",
                "X-Account-ID": str(other.id),
            })
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "ACCOUNT_ACCESS_DENIED"

        row = _latest(db, auth_audit.ACCOUNT_ACCESS_DENIED)
        assert row is not None
        assert row.success is False
        assert json.loads(row.detail)["code"] == "ACCOUNT_ACCESS_DENIED"
