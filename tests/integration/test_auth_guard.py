"""B2 全局认证边界：401/403 负向用例与账本可见性。

AUTH_GUARD_ENABLED 默认开启；关闭必须显式设 AUTH_GUARD_ENABLED=0，不靠缺省表达。
"""
import asyncio
import uuid

import pytest

import database
import models
from main import app
from middleware.auth_guard import AuthGuardMiddleware, auth_guard_enabled
from test_support.auth import ensure_test_user, issue_test_token
from test_support.http_client import IsolatedTestClient

BOOTSTRAP_BODY = {"taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"}


@pytest.fixture
def member(db):
    user = ensure_test_user(db, username="guard-member", password="guard-pass-1", role="user")
    token = issue_test_token(db, user)
    return user, {"Authorization": f"Bearer {token}",
                  "X-Account-ID": str(user.account_id)}


@pytest.fixture
def other_account(client, db):
    # 真实管理员创建完整账套及永久代际，而非只裸造 accounts 行。
    created = client.post("/api/accounts", json={
        "name": "另一账本", "type": "company", "code": f"guard-{uuid.uuid4().hex[:8]}",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert created.status_code == 200, created.text
    row = db.get(models.Account, created.json()["id"])
    assert row.ledger_uid == created.json()["ledger_uid"]
    return row


def _business_snapshot(db):
    """拒绝可写认证失败审计，除此以外全部已映射业务/凭证/权限表不变。"""
    db.expire_all()
    return tuple(
        (table.name, tuple(tuple(row) for row in db.execute(
            table.select().order_by(*table.primary_key.columns))))
        for table in database.Base.metadata.sorted_tables
        if table.name != "auth_audit_logs"
    )


def _product_body(tag):
    return {
        "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": f"合成认证商品-{tag}", "sku": f"GUARD-{tag}", "unit": "个",
        "purchase_price": 10, "sale_price": 20, "category": "测试",
    }


def _code(response):
    return response.json()["error"]["code"]


class TestAuthGuard:
    def test_fake_token_401(self, client):
        resp = client.get("/api/products", headers={"Authorization": "Bearer fake-token"})
        assert resp.status_code == 401, resp.text
        assert _code(resp) == "AUTH_TOKEN_INVALID"

    def test_non_admin_create_account_403(self, client, member):
        _, headers = member
        resp = client.post("/api/accounts", headers=headers, json={})
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "ADMIN_REQUIRED"

    def test_account_list_filtered_by_membership(self, client, member, other_account):
        user, headers = member
        resp = client.get("/api/accounts", headers=headers)
        assert resp.status_code == 200, resp.text
        assert [row["id"] for row in resp.json()] == [user.account_id]

        admin = client.get("/api/accounts")
        assert admin.status_code == 200, admin.text
        assert {row["id"] for row in admin.json()} >= {user.account_id, other_account.id}

    def test_member_own_account_allowed(self, client, member, other_account, db):
        user, headers = member
        visible = client.get("/api/accounts", headers=headers)
        assert visible.status_code == 200, visible.text
        own_book, = visible.json()
        assert own_book["id"] == user.account_id
        admin_books = client.get("/api/accounts")
        assert admin_books.status_code == 200, admin_books.text
        foreign_book = next(row for row in admin_books.json() if row["id"] == other_account.id)
        own = {**headers, "X-Ledger-UID": own_book["ledger_uid"]}
        foreign = {"X-Account-ID": str(foreign_book["id"]), "X-Ledger-UID": foreign_book["ledger_uid"]}
        assert own["X-Ledger-UID"] != foreign["X-Ledger-UID"]

        own_product = client.post("/api/products", headers=own, json=_product_body("OWN"))
        foreign_product = client.post("/api/products", headers=foreign, json=_product_body("OTHER"))
        assert own_product.status_code == 200, own_product.text
        assert foreign_product.status_code == 200, foreign_product.text
        own_id = own_product.json()["entity_id"]
        foreign_id = foreign_product.json()["entity_id"]
        before = _business_snapshot(db)

        resp = client.get("/api/products", headers=own)
        assert resp.status_code == 200, resp.text
        assert own_id in {row["id"] for row in resp.json()["items"]}
        assert foreign_id not in {row["id"] for row in resp.json()["items"]}

        # 管理员可查真实存在、明确代际的另一账本，不可用裸数字访问不存在账本。
        admin = client.get("/api/products", headers=foreign)
        assert admin.status_code == 200, admin.text
        assert foreign_id in {row["id"] for row in admin.json()["items"]}
        assert own_id not in {row["id"] for row in admin.json()["items"]}
        assert db.get(models.Account, 999) is None
        missing = client.get("/api/products", headers={"X-Account-ID": "999"})
        assert missing.status_code == 409, missing.text
        assert _code(missing) == "LEDGER_IDENTITY_MISMATCH"
        assert "items" not in missing.json()

        # 只持有其他账套的编号/永久UID仍没有成员权；缺/错代际不被自动补正。
        for method, payload in (("GET", None), ("POST", _product_body("FORBIDDEN"))):
            for offered, status, code in (
                ({**headers, **foreign}, 403, "ACCOUNT_ACCESS_DENIED"),
                ({**own, "X-Ledger-UID": foreign["X-Ledger-UID"]}, 409, "LEDGER_IDENTITY_MISMATCH"),
                (headers, 409, "LEDGER_IDENTITY_MISMATCH"),
            ):
                rejected = client.request(method, "/api/products", headers=offered,
                                          bind_ledger=False, json=payload)
                assert rejected.status_code == status, rejected.text
                assert _code(rejected) == code
                assert "items" not in rejected.json() and "entity_id" not in rejected.json()
                assert _business_snapshot(db) == before

    def test_bootstrap_blocked_when_users_exist(self, client, member):
        resp = client.post("/api/bootstrap/init", json=BOOTSTRAP_BODY)
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "BOOTSTRAP_ALREADY_INITIALIZED"

    def test_public_paths_without_token(self):
        with IsolatedTestClient(app, token_provider=False) as raw:
            assert raw.get("/api/health").status_code == 200
            assert raw.get("/api/enums").status_code == 200

    def test_non_admin_update_account_403(self, client, member):
        user, headers = member
        resp = client.put(f"/api/accounts/{user.account_id}", headers=headers, json={})
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "ADMIN_REQUIRED"

    def test_must_change_password_blocks_admin_api(self, client, db):
        user = ensure_test_user(db, username="pwd-pending", password="pwd-pending-1",
                                role="admin")
        database.set_maintenance_mode(True)
        try:
            user.must_change_password = True
            db.commit()
        finally:
            database.set_maintenance_mode(False)
        token = issue_test_token(db, user)
        resp = client.get("/api/auth/users",
                          headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "PASSWORD_CHANGE_REQUIRED"

    def test_temp_password_blocks_business_write_until_changed(self, client, db):
        """临时密码用户直接写业务接口被拒，改密后恢复（覆盖 106 处 get_operator）。"""
        user = ensure_test_user(db, username="temp-pwd", password="temp-pass-1",
                                role="user")
        database.set_maintenance_mode(True)
        try:
            user.must_change_password = True
            db.commit()
        finally:
            database.set_maintenance_mode(False)
        token = issue_test_token(db, user)
        headers = {"Authorization": f"Bearer {token}",
                   "X-Account-ID": str(user.account_id)}
        body = {
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"改密拦截-{uuid.uuid4().hex[:8]}",
            "sku": f"PWD-{uuid.uuid4().hex[:8]}", "unit": "个",
            "purchase_price": 10.00, "sale_price": 20.00, "category": "测试",
        }

        blocked = client.post("/api/products", json=body, headers=headers)
        assert blocked.status_code == 403, blocked.text
        assert _code(blocked) == "PASSWORD_CHANGE_REQUIRED"

        changed = client.post("/api/auth/change-password", json={
            "old_password": "temp-pass-1", "new_password": "temp-pass-2",
        }, headers={"Authorization": f"Bearer {token}"})
        assert changed.status_code == 200, changed.text

        new_token = issue_test_token(db, user)
        allowed = client.post("/api/products", json=body,
                              headers={"Authorization": f"Bearer {new_token}",
                                       "X-Account-ID": str(user.account_id)})
        assert allowed.status_code in (200, 201), allowed.text

    def test_default_guard_blocks_without_token(self, monkeypatch):
        """缺省即开启：不设置环境变量也必须拒绝无令牌请求。"""
        monkeypatch.delenv("AUTH_GUARD_ENABLED", raising=False)
        with IsolatedTestClient(app, token_provider=False) as raw:
            resp = raw.get("/api/products")
        assert resp.status_code == 401, resp.text
        assert _code(resp) == "AUTH_REQUIRED"

    def test_explicit_disable_does_not_block(self, client, db, monkeypatch):
        """显式关闭只停用旧 AuthGuard；独立永久账套授权仍拒匿名数据访问。"""
        monkeypatch.delenv("AUTH_GUARD_ENABLED", raising=False)
        assert auth_guard_enabled()
        monkeypatch.setenv("AUTH_GUARD_ENABLED", "0")
        assert not auth_guard_enabled()

        # 独立验证旧中间件开关确实委托下游，而非测试专用关闭生产账套保护。
        reached = []

        async def downstream(scope, receive, send):
            reached.append(scope["path"])

        asyncio.run(AuthGuardMiddleware(downstream)(
            {"type": "http", "path": "/api/products", "method": "GET", "headers": []},
            None, None))
        assert reached == ["/api/products"]

        books = client.get("/api/accounts")
        assert books.status_code == 200, books.text
        book = books.json()[0]
        headers = {"X-Account-ID": str(book["id"]), "X-Ledger-UID": book["ledger_uid"]}
        before = _business_snapshot(db)
        with IsolatedTestClient(app, token_provider=False) as raw:
            # 无声明操作入口先被通道拦截；真实网页通道仍不赋予登录身份。
            no_channel = raw.request("POST", "/api/products", headers=headers,
                                     bind_ledger=False, json=_product_body("ANON"))
            assert no_channel.status_code == 403, no_channel.text
            assert _code(no_channel) == "ENDPOINT_NOT_ALLOWED_FOR_AI"
            assert _business_snapshot(db) == before
            for method, payload in (("GET", None), ("POST", _product_body("ANON"))):
                resp = raw.request(method, "/api/products", headers={**headers, "X-Operator": "user"},
                                   bind_ledger=False, json=payload)
                assert resp.status_code == 401, resp.text
                assert _code(resp) == "AUTH_REQUIRED"
                assert _business_snapshot(db) == before
        allowed = client.get("/api/products", headers=headers)
        assert allowed.status_code == 200, allowed.text
        assert _business_snapshot(db) == before

    @pytest.mark.parametrize("method,path,payload", [
        ("GET", "/api/invoices", None),
        ("POST", "/api/invoices/quick", {}),
    ], ids=["read", "write"])
    def test_instance_and_account_headers_without_token_rejected(
            self, client, monkeypatch, method, path, payload):
        """GT-D05 形状：只带实例头与账本头、不带登录令牌。

        读被 401 拦下；写也在进路由前被 401 拦下，不会落到参数校验的 422。
        """
        monkeypatch.delenv("AUTH_GUARD_ENABLED", raising=False)
        account_id = client.get("/api/accounts").json()[0]["id"]
        with IsolatedTestClient(app, token_provider=False) as raw:
            resp = raw.request(method, path, headers={"X-Account-ID": str(account_id)}, json=payload)
        assert resp.status_code == 401, resp.text
        assert _code(resp) == "AUTH_REQUIRED"


def test_control_table_authority_is_connection_context_and_table_local(client, db):
    """A control write cannot open business DML, even concurrently or through SQL aliases."""
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import column, table, text, update
    from commands.confirmation import PendingCommand, new_token, pending_command_store
    from errors import BusinessError, ErrorCode
    from helpers import get_account_id
    from tests.integration.test_ledger_identity import _physical_snapshot

    from helpers import guarded_test_engine
    engine = guarded_test_engine(db)
    account_id = get_account_id()
    before = _physical_snapshot(engine)
    marker = new_token()
    candidate = PendingCommand(token=marker, command_name="SyntheticControlOnly",
                               summary="合成控制表回归", payload={}, account_id=account_id, operator="ai")
    pending = pending_command_store._dml_table()
    other = models.Account.__table__
    business_update = other.update().where(other.c.id == account_id).values(name="合成不应写入")

    def reject(operation):
        with pytest.raises(BusinessError) as denied:
            operation()
        assert denied.value.code is ErrorCode.SECURITY_VIOLATION

    def independent_writer():
        # A separate worker has no ordinary business-write authority.
        with engine.connect() as unrelated:
            reject(lambda: unrelated.execute(business_update))

    assert not database._request_write_perm.get()
    assert not database._maintenance_mode
    with engine.connect() as connection:
        with database.control_table_write(connection, "pending_command_confirms"):
            assert not database._maintenance_mode
            with ThreadPoolExecutor(max_workers=1) as workers:
                workers.submit(independent_writer).result(timeout=10)
            with engine.connect() as unrelated:
                reject(lambda: unrelated.execute(business_update))
                reject(lambda: unrelated.execute(pending.delete().where(pending.c.token == marker)))

            reject(lambda: connection.execute(business_update))
            reject(lambda: connection.execute(text("UPDATE accounts SET name='不应写入' WHERE id=:id"),
                                              {"id": account_id}))
            reject(lambda: connection.exec_driver_sql("WITH wanted AS (SELECT 1) DELETE FROM accounts"))
            reject(lambda: connection.exec_driver_sql("CREATE TABLE not_a_control_table (id INTEGER)"))
            reject(lambda: connection.exec_driver_sql("DELETE FROM main.pending_command_confirms"))
            wrong_schema = table("pending_command_confirms", column("token"), schema="temp")
            reject(lambda: connection.execute(wrong_schema.delete()))
            disguised = other.alias("pending_command_confirms")
            reject(lambda: connection.execute(update(disguised).values(name="合成伪装目标")))
            reject(lambda: connection.execute(models.AuthAuditLog.__table__.delete()))

            # A nested scope must restore the outer grant even on exception.
            with pytest.raises(RuntimeError, match="synthetic nesting"):
                with database.control_table_write(connection, "pending_command_confirms"):
                    raise RuntimeError("synthetic nesting")
            with pytest.raises(BusinessError):
                with database.control_table_write(connection, "auth_audit_logs"):
                    pass
            candidate.created_at = 1.0
            pending_command_store._insert(connection, candidate)
            assert connection.execute(pending.select().where(pending.c.token == marker)).scalar() == marker
            connection.rollback()

        # No grant survives the outer scope.
        reject(lambda: connection.execute(pending.delete().where(pending.c.token == marker)))
        reject(lambda: connection.execute(business_update))
    assert not database._maintenance_mode
    assert _physical_snapshot(engine) == before


def test_auth_denial_audit_remains_real_and_insert_only(client, db):
    from sqlalchemy import MetaData
    from errors import BusinessError, ErrorCode
    from tests.integration.test_ledger_identity import _physical_snapshot

    from helpers import guarded_test_engine
    engine = guarded_test_engine(db)
    before = _physical_snapshot(engine, omit=("auth_audit_logs",))
    audits = models.AuthAuditLog.__table__
    with engine.connect() as connection:
        old_ids = set(connection.execute(audits.select().with_only_columns(audits.c.id)).scalars())
    # The ordinary fixture resolves its default valid user even when an
    # explicit invalid token wins. That setup may create a test membership.
    # Use a genuinely unauthenticated client so no fixture write is mistaken
    # for an effect of the rejected request.
    from test_support.http_client import IsolatedTestClient
    with IsolatedTestClient(app, token_provider=False) as unauthenticated:
        response = unauthenticated.get(
            "/api/products", headers={"Authorization": "Bearer invalid-control-approval-token"})
    assert response.status_code == 401 and _code(response) == "AUTH_TOKEN_INVALID"
    with engine.connect() as connection:
        rows = connection.execute(audits.select()).mappings().all()
        new_rows = [row for row in rows if row["id"] not in old_ids]
        assert len(new_rows) == 1 and new_rows[0]["event_type"] == "AUTH_TOKEN_INVALID"
        assert new_rows[0]["success"] is False
        actual = audits.to_metadata(MetaData(), schema="main")
        with database.control_table_write(connection, "auth_audit_logs"):
            for operation in (actual.update().where(actual.c.id == new_rows[0]["id"]).values(success=True),
                              actual.delete().where(actual.c.id == new_rows[0]["id"])):
                with pytest.raises(BusinessError) as denied:
                    connection.execute(operation)
                assert denied.value.code is ErrorCode.SECURITY_VIOLATION
    assert _physical_snapshot(engine, omit=("auth_audit_logs",)) == before


def test_confirmation_cleanup_removes_physical_expired_rows_and_preserves_live_cards(client, db):
    import time
    from commands.confirmation import PendingCommand, TOKEN_TTL, new_token, pending_command_store
    from middleware.confirm_middleware import confirm_store
    from helpers import get_account_id
    from tests.integration.test_ledger_identity import _physical_snapshot

    from helpers import guarded_test_engine
    engine = guarded_test_engine(db)
    account_id = get_account_id()
    before = _physical_snapshot(engine, omit=("pending_confirms", "pending_command_confirms"))
    now = time.time()
    expired, live, legacy_expired, legacy_live = (new_token() for _ in range(4))
    for token, created_at in ((expired, now - TOKEN_TTL - 60), (live, now)):
        pending_command_store.put(PendingCommand(
            token=token, command_name="SyntheticCleanup", summary="合成过期清理记录",
            payload={}, account_id=account_id, operator="ai", created_at=created_at))
    for token, created_at in ((legacy_expired, now - TOKEN_TTL - 60), (legacy_live, now)):
        confirm_store.put(token, {"method": "POST", "path": "/api/synthetic-cleanup",
                                 "created_at": created_at})

    def actual_cards(store, tokens):
        table = store._dml_table()
        with engine.connect() as connection:
            return {row["token"]: dict(row) for row in connection.execute(
                table.select().where(table.c.token.in_(tokens))).mappings()}

    try:
        original = actual_cards(pending_command_store, (expired, live))
        original_legacy = actual_cards(confirm_store, (legacy_expired, legacy_live))
        assert set(original) == {expired, live}
        assert set(original_legacy) == {legacy_expired, legacy_live}
        # get() alone hides expired rows, so verify actual SQL physical removal.
        assert pending_command_store.get(expired) is None
        assert confirm_store.get(legacy_expired) is None
        pending_command_store.purge_expired()
        confirm_store.cleanup_expired()
        assert actual_cards(pending_command_store, (expired, live)) == {live: original[live]}
        assert actual_cards(confirm_store, (legacy_expired, legacy_live)) == {legacy_live: original_legacy[legacy_live]}
        assert pending_command_store.get(live) is not None
        assert confirm_store.get(legacy_live) is not None
        assert _physical_snapshot(engine, omit=("pending_confirms", "pending_command_confirms")) == before
    finally:
        pending_command_store.remove(live)
        confirm_store.remove(legacy_live)


def test_raw_driver_sql_cannot_write_business_outside_permission_or_across_threads(client, db):
    """Physical driver SQL follows the same permission as SQLAlchemy text()."""
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import event, text
    from errors import BusinessError, ErrorCode
    from helpers import get_account_id, guarded_test_engine
    from tests.integration.test_ledger_identity import _physical_snapshot

    engine = guarded_test_engine(db)
    assert event.contains(engine, "before_cursor_execute", database._guard_driver_cursor)
    account_id = get_account_id()
    before = _physical_snapshot(engine)
    attempts = (
        "UPDATE accounts SET name='合成禁止修改' WHERE id=:aid",
        "/* leading comment */ UPDATE accounts SET name='合成禁止修改' WHERE id=:aid",
        "WITH target AS (SELECT :aid AS id) UPDATE accounts SET name='合成禁止修改' "
        "WHERE id IN (SELECT id FROM target)",
        # A comment mentioning a row lock must not exempt a real WITH UPDATE.
        "WITH target AS (SELECT :aid AS id) UPDATE accounts SET name='合成禁止修改' "
        "WHERE id IN (SELECT id FROM target) -- FOR UPDATE",
    )

    def deny(connection, statement):
        for operation in (lambda: connection.execute(text(statement), {"aid": account_id}),
                          lambda: connection.exec_driver_sql(statement, {"aid": account_id})):
            with pytest.raises(BusinessError) as refused:
                operation()
            assert refused.value.code is ErrorCode.SECURITY_VIOLATION

    assert not database._request_write_perm.get()
    assert not database._maintenance_mode
    with engine.connect() as connection:
        for statement in attempts:
            deny(connection, statement)
        assert connection.exec_driver_sql("SELECT id FROM accounts WHERE id=?", (account_id,)).scalar_one() == account_id

    def unprivileged_worker():
        assert not database._request_write_perm.get()
        with engine.connect() as connection:
            deny(connection, attempts[0])

    # A concurrently authorized request must not provide transport permission
    # for a separate worker, including on a real protected driver connection.
    permission = database._request_write_perm.set(True)
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            workers.submit(unprivileged_worker).result(timeout=10)
    finally:
        database._request_write_perm.reset(permission)
    assert _physical_snapshot(engine) == before


def test_raw_driver_sql_ddl_and_authorized_dml_share_existing_guard():
    """Use a disposable in-memory DB with the production engine factory."""
    from sqlalchemy import text
    from errors import BusinessError, ErrorCode

    assert not database._maintenance_mode
    assert not database._request_write_perm.get()
    engine = database._make_engine("sqlite:///:memory:")

    def deny(connection, statement):
        for operation in (lambda: connection.execute(text(statement)),
                          lambda: connection.exec_driver_sql(statement)):
            with pytest.raises(BusinessError) as rejected:
                operation()
            assert rejected.value.code is ErrorCode.SECURITY_VIOLATION

    try:
        with engine.connect() as connection:
            for statement in ("CREATE TABLE synthetic_driver_probe (id INTEGER, amount INTEGER)",
                              "/* comment */ CREATE TABLE synthetic_driver_probe (id INTEGER, amount INTEGER)",
                              "-- comment\n; CREATE TABLE synthetic_driver_probe (id INTEGER, amount INTEGER)"):
                deny(connection, statement)
            assert connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE name='synthetic_driver_probe'").first() is None
            # Only the existing explicit offline/maintenance privilege allows DDL.
            database.set_maintenance_mode(True)
            try:
                connection.exec_driver_sql("CREATE TABLE synthetic_driver_probe (id INTEGER, amount INTEGER)")
                connection.commit()
            finally:
                database.set_maintenance_mode(False)

            deny(connection, "INSERT INTO synthetic_driver_probe VALUES (1, 1)")
            assert connection.exec_driver_sql("SELECT count(*) FROM synthetic_driver_probe").scalar_one() == 0
            connection.rollback()
            permission = database._request_write_perm.set(True)
            try:
                # Request write authority permits normal DML, never schema modification.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                connection.exec_driver_sql("INSERT INTO synthetic_driver_probe VALUES (?, ?)", (1, 1))
                connection.exec_driver_sql(
                    "WITH target AS (SELECT 1 AS id) UPDATE synthetic_driver_probe "
                    "SET amount=2 WHERE id IN (SELECT id FROM target)")
                deny(connection, "/* leading comment */ DROP TABLE synthetic_driver_probe")
                deny(connection, "ALTER TABLE synthetic_driver_probe ADD COLUMN extra INTEGER")
                assert connection.exec_driver_sql("SELECT amount FROM synthetic_driver_probe").scalar_one() == 2
                connection.commit()
            finally:
                database._request_write_perm.reset(permission)

            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
            assert connection.exec_driver_sql("SELECT amount FROM synthetic_driver_probe").scalar_one() == 2
            connection.rollback()
            deny(connection, "DELETE FROM synthetic_driver_probe")

            database.set_maintenance_mode(True)
            try:
                connection.exec_driver_sql("DROP TABLE synthetic_driver_probe")
                connection.commit()
            finally:
                database.set_maintenance_mode(False)
    finally:
        engine.dispose()
