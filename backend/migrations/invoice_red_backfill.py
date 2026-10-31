"""历史红字发票补齐记账日期/变更类型（#90）。

只处理本功能上线前的旧红票：当时没有 change_type/booked_date，默认均为 normal/not_required。
新红票创建时就写入 correction/return/allowance 和审核状态，不会被本迁移误标。
"""
from sqlalchemy import inspect, text


def run(engine, Base):
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    if not inspector.has_table("invoices"):
        return
    columns = {column["name"] for column in inspector.get_columns("invoices")}
    required = {"booked_date_l1", "change_type_l1", "review_status_l1"}
    if not required.issubset(columns):
        return
    with engine.begin() as conn:
        result = conn.execute(text(
            "UPDATE invoices SET "
            "booked_date_l1 = DATE(issue_date_l1), "
            "change_type_l1 = 'correction', "
            "review_status_l1 = 'confirmed' "
            "WHERE (is_normal_invoice = 0 OR related_original_invoice_id IS NOT NULL) "
            "AND booked_date_l1 IS NULL "
            "AND (change_type_l1 IS NULL OR change_type_l1 = 'normal') "
            "AND (review_status_l1 IS NULL OR review_status_l1 = 'not_required')"
        ))
        if result.rowcount:
            print(f"[InvoiceRedBackfill] 历史红票补齐记账日期 {result.rowcount} 条")
