"""GT-D12：为已落库的所得税申报快照补记「本年累计实际应纳所得税额」。

该列此前不存在，看快照的人只能拿「本年累计已预缴 + 特定业务预缴 + 本期应补」反推。
对口径一致的快照，三者之和就是累计实际应纳。GT-D11 修复前产生的负数应补行
（当季减累计得出的 -1350）无法据此还原累计数，保持 NULL 交给重报/人工核对，
不猜数。只填 NULL，不覆盖已落库值，重复执行无副作用。
"""
from sqlalchemy import inspect, text


def run(engine, Base):
    inspector = inspect(engine)
    if not inspector.has_table("income_tax_declarations"):
        return
    columns = {c["name"] for c in inspector.get_columns("income_tax_declarations")}
    if "cumulative_actual_tax_payable_l1" not in columns:
        return
    with engine.connect() as conn:
        result = conn.execute(text(
            "UPDATE income_tax_declarations SET cumulative_actual_tax_payable_l1 = "
            "COALESCE(declared_prepaid_cumulative_l1, 0) "
            "+ COALESCE(special_business_prepaid_l1, 0) "
            "+ COALESCE(tax_supplement_l1, 0) "
            "WHERE cumulative_actual_tax_payable_l1 IS NULL "
            "AND COALESCE(tax_supplement_l1, 0) >= 0"
        ))
        conn.commit()
        if result.rowcount:
            print(f"[GT-D12] income_tax_declarations 回填累计实际应纳 {result.rowcount} 行")
