"""偿还分配明细回填迁移（#305）。

#304 之前的直接偿还把归属写在 personal_advance_repayments.advance_id 上；
#305 起归属真相源改为 personal_advance_repayment_allocations 分配明细，
paid_amount_l4 / allocation_status 都由明细派生。本迁移把存量指定偿还补成
明细行（冲红状态随偿还记录带过去），再按明细活跃行重算各偿还记录的
allocation_status。幂等：已有明细行的偿还记录不重复补，状态重算可重复跑。
"""
from sqlalchemy import inspect, text

from operation_result import EntityType

REPAYMENT_SOURCE_TYPE = EntityType.PERSONAL_ADVANCE_REPAYMENT.value


def run(engine, Base):
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    if not inspector.has_table("personal_advance_repayments"):
        return
    if not inspector.has_table("personal_advance_repayment_allocations"):
        return
    repayment_columns = {c["name"] for c in inspector.get_columns("personal_advance_repayments")}
    if "allocation_status" not in repayment_columns:
        # 列还没加上（auto_migrate 未跑）：先按 pending 兜底，重算语句之后仍会落到正确值
        return

    with engine.begin() as conn:
        backfill = conn.execute(text(
            "INSERT INTO personal_advance_repayment_allocations "
            "(account_id, repayment_id, advance_id, amount_l1, source_type, source_id, "
            " is_reversed, created_at) "
            "SELECT r.account_id, r.id, r.advance_id, r.amount_l1, "
            f"       '{REPAYMENT_SOURCE_TYPE}', r.id, "
            "       COALESCE(r.is_reversed, 0), COALESCE(r.created_at, CURRENT_TIMESTAMP) "
            "FROM personal_advance_repayments r "
            "WHERE r.advance_id IS NOT NULL "
            "AND NOT EXISTS ("
            "    SELECT 1 FROM personal_advance_repayment_allocations a "
            "    WHERE a.repayment_id = r.id AND a.advance_id = r.advance_id)"
        ))
        recompute = conn.execute(text(
            "UPDATE personal_advance_repayments SET allocation_status = CASE "
            "WHEN ABS(COALESCE((SELECT SUM(a.amount_l1) "
            "           FROM personal_advance_repayment_allocations a "
            "           WHERE a.repayment_id = personal_advance_repayments.id "
            "             AND a.is_reversed = 0), 0) - amount_l1) < 0.005 "
            "THEN 'allocated' ELSE 'pending' END"
        ))
        if backfill.rowcount or recompute.rowcount:
            print("[RepaymentAllocations] 偿还分配明细回填 "
                  f"{backfill.rowcount} 行，allocation_status 重算 {recompute.rowcount} 行")
