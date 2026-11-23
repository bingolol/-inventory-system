"""模板 14：银行对账

业务流程：录入对账单 → 生成调节表 → 确认调节表
月结前读取预检，已有但未确认的调节表会阻断月结。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _client import post, get, extract_id


def create_bank_statement(bank_account_id, period_start, period_end,
                          basis_source_type, basis_source_detail, basis_confirmed,
                          opening_balance=None, closing_balance=None, lines=None):
    """创建银行对账单。走 POST /api/bank/statement。

    参数：
        bank_account_id: 银行账户 ID，余额依据只归属这个账户
        period_start, period_end: 对账单期间 "YYYY-MM-DD"
        basis_source_type: 依据录入方式，取值见 /api/enums 的 evidence_source_type
        basis_source_detail: 依据正文（原件路径与 SHA256、观察时点、勾稽说明）
        basis_confirmed: 该余额依据是否已人工核对确认
        opening_balance: 银行原文期初余额；银行没给就留 None，不是 0
        closing_balance: 银行原文期末余额；银行没给就留 None，不是 0
                         期初与期末至少给一端，两端都空会被拒
        lines: 对账明细 [{"transaction_date": "2026-06-15", "amount": 101700, "description": "收款"}, ...]
               amount 正数=收款，负数=付款
    """
    return post("/api/bank/statement", {
        "bank_account_id": bank_account_id,
        "period_start": period_start,
        "period_end": period_end,
        "opening_balance": opening_balance,
        "closing_balance": closing_balance,
        "basis_source_type": basis_source_type,
        "basis_source_detail": basis_source_detail,
        "basis_confirmed": basis_confirmed,
        "lines": lines or [],
    })


def run_bank_reconcile(period):
    """执行银行对账（生成调节表）。走 POST /api/bank/reconcile?period=YYYY-MM

    参数：
        period: 对账期间 "YYYY-MM"（如 "2026-06"）
    """
    return post(f"/api/bank/reconcile?period={period}", {})


def get_bank_reconciliation(period):
    """查询银行存款余额调节表。走 GET /api/bank/reconciliation?period=YYYY-MM

    返回字段含 id（用于 confirm_bank_reconciliation）。
    """
    return get(f"/api/bank/reconciliation?period={period}")


def confirm_bank_reconciliation(reconciliation_id):
    """确认银行余额调节表（status=confirmed）。走 POST /api/bank/reconciliation/{id}/confirm

    月结前读取预检，已有但未确认的调节表会阻断月结。
    """
    return post(f"/api/bank/reconciliation/{reconciliation_id}/confirm", {})


# === 端到端示例 ===
if __name__ == "__main__":
    from _client import set_account
    set_account(1)

    print("1. 创建 6 月银行对账单")
    accounts = get("/api/bank-accounts")
    items = accounts.get("items", accounts) if isinstance(accounts, dict) else accounts
    bank_account_id = items[0]["id"]
    bank_end = 500000 + 101700 - 113000 - 25000 - 3000 - 50 + 120
    stmt = create_bank_statement(
        bank_account_id=bank_account_id,
        period_start="2026-06-01",
        period_end="2026-06-30",
        opening_balance=500000,
        closing_balance=bank_end,
        basis_source_type="system_query",
        basis_source_detail="示例：按银行对账单原文录入，原件路径与指纹在此写明",
        basis_confirmed=True,
        lines=[
            {"transaction_date": "2026-06-22", "amount": 101700, "description": "收款"},
            {"transaction_date": "2026-06-25", "amount": -113000, "description": "付款采购"},
            {"transaction_date": "2026-06-28", "amount": -50, "description": "手续费"},
        ],
    )
    print(f"   {stmt}")

    print("\n2. 执行对账（生成调节表）")
    recon = run_bank_reconcile(period="2026-06")
    print(f"   {recon}")

    print("\n3. 查询调节表 ID")
    rec_data = get_bank_reconciliation(period="2026-06")
    print(f"   {rec_data}")
    rec_id = None
    if isinstance(rec_data, list) and rec_data:
        rec_id = rec_data[0].get("id")
    elif isinstance(rec_data, dict):
        rec_id = rec_data.get("id")
        if not rec_id:
            items_r = rec_data.get("items", [])
            if items_r:
                rec_id = items_r[0].get("id")
    print(f"   rec_id={rec_id}")

    print("\n4. 确认调节表")
    if rec_id:
        conf = confirm_bank_reconciliation(rec_id)
        print(f"   {conf}")
