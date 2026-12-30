"""正式HTTP目标必须由项目连接工厂观察到实际写入，不用裸SQLite冒充。"""
from sqlalchemy import event
from helpers import get_account_id, make_headers

import database
from models import OperationLog, Supplier


def test_supplier_fixture_exercises_same_physical_watch_as_application(client, db):
    account_id = get_account_id()
    app_engine = database.get_engine()
    assert db.get_bind() is not app_engine
    assert event.contains(app_engine, "after_cursor_execute", database._observe_executed_dml)
    observed = []

    def capture(_conn, cursor, _statement, _params, context, _executemany):
        typed = getattr(getattr(context, "compiled", None), "statement", None)
        table = getattr(getattr(typed, "table", None), "name", None)
        if table in ("suppliers", "operation_logs") and context.isinsert:
            observed.append((table, cursor.rowcount))

    event.listen(app_engine, "after_cursor_execute", capture)
    try:
        response = client.post("/api/suppliers", headers=make_headers(account_id=account_id),
                               json={"name": "物理入口合成供应商", "confirm_duplicate_name": False})
    finally:
        event.remove(app_engine, "after_cursor_execute", capture)
    assert response.status_code == 200, response.text
    supplier = db.query(Supplier).filter_by(account_id=account_id, name="物理入口合成供应商").one()
    assert db.query(OperationLog).filter_by(account_id=account_id, entity_id=supplier.id,
                                           operation="create", entity_type="supplier").count() == 1
    assert observed == [("suppliers", 1), ("operation_logs", 1)]
