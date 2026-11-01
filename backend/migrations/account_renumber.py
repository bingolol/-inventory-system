"""科目编号改造迁移（#164）：把《小企业会计准则》附录的成本类编号让回成本类。

资本公积 4001→3002、盈余公积 4101→3101，腾出的 4001 用作 生产成本（项目成本归集中转）。
只改 LedgerAccount 的编号主数据，不动任何已过账凭证：旧编号必须零凭证、零余额才允许迁，
否则拒绝——改写历史凭证会破坏审计轨迹。缺科目按账套播种路径补齐。
"""
from decimal import Decimal

import models
from account_codes import CAPITAL_RESERVE, CHART_OF_ACCOUNTS, SURPLUS_RESERVE
from crud.base import log_op
from models_finance import Ledger, LedgerAccount, LedgerAccountBalance

# (账套原编号, 附录编号, 科目名称)
RENUMBERS = (
    ("4001", CAPITAL_RESERVE, "资本公积"),
    ("4101", SURPLUS_RESERVE, "盈余公积"),
)


def _line_count(db, account_row_id: int) -> int:
    return db.query(models.AccountMoveLine).filter_by(ledger_account_id=account_row_id).count()


def _chart_entry(code: str):
    for chart_code, name, atype in CHART_OF_ACCOUNTS:
        if chart_code == code:
            return name, atype
    raise ValueError(f'科目表缺少 {code}')


def audit_renumber(db, ledger_id: int) -> dict:
    """逐个编号报告现场状态；blockers 非空表示不可自动迁。"""
    items = []
    for old_code, new_code, name in RENUMBERS:
        old_row = db.query(LedgerAccount).filter_by(ledger_id=ledger_id, code=old_code).first()
        new_row = db.query(LedgerAccount).filter_by(ledger_id=ledger_id, code=new_code).first()
        detail = {
            "old_code": old_code, "new_code": new_code, "expected_name": name,
            "old_exists": old_row is not None,
            "old_name": old_row.name if old_row else None,
            "old_is_new_caliber": bool(old_row and old_row.name != name),
            "new_exists": new_row is not None,
            "lines": None, "balance": None, "blockers": [],
        }
        if old_row is not None and old_row.name == name:
            balance = db.query(LedgerAccountBalance).filter_by(ledger_account_id=old_row.id).first()
            detail["lines"] = _line_count(db, old_row.id)
            detail["balance"] = (balance.balance_l4 if balance and balance.balance_l4 is not None
                                 else Decimal("0"))
            if detail["lines"]:
                detail["blockers"].append(f"{old_code} 有 {detail['lines']} 条凭证行，禁止改编号")
            if detail["balance"]:
                detail["blockers"].append(f"{old_code} 余额 {detail['balance']} 非零，禁止改编号")
        items.append(detail)
    return {
        "ledger_id": ledger_id,
        "items": items,
        "actionable": [item for item in items
                       if item["old_exists"] and not item["old_is_new_caliber"]
                       and not item["new_exists"] and not item["blockers"]],
    }


def apply_renumber(db, ledger_id: int) -> dict:
    """执行迁移：先审计，再改编号，最后按播种路径补缺失科目。"""
    audit = audit_renumber(db, ledger_id)
    if any(item["blockers"] for item in audit["items"]):
        raise ValueError(f"存在不可自动迁移的科目: {audit['items']}")

    changed = []
    for item in audit["actionable"]:
        old_code, new_code = item["old_code"], item["new_code"]
        row = db.query(LedgerAccount).filter_by(ledger_id=ledger_id, code=old_code).first()
        name, atype = _chart_entry(new_code)
        row.code, row.name, row.account_type = new_code, name, atype
        db.flush()
        changed.append({"from": old_code, "to": new_code, "ledger_account_id": row.id})

    seeded = _seed_missing(db, ledger_id)
    _log(db, ledger_id, changed, seeded)
    return {"renumbered": changed, "seeded": seeded, "audit": audit}


def _seed_missing(db, ledger_id: int) -> list:
    """按 get_or_create_ledger_id 的补建逻辑，补齐账本缺失科目（如 4001 生产成本）。"""
    existing = {la.code for la in db.query(LedgerAccount.code).filter_by(ledger_id=ledger_id)}
    created = []
    for code, name, atype in CHART_OF_ACCOUNTS:
        if code in existing:
            continue
        row = LedgerAccount(ledger_id=ledger_id, code=code, name=name, account_type=atype, is_leaf=True)
        db.add(row)
        db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=row.id, balance_l4=0,
                                    debit_total_l4=0, credit_total_l4=0))
        created.append(code)
    return created


def _log(db, ledger_id: int, changed: list, seeded: list) -> None:
    ledger = db.query(Ledger).get(ledger_id)
    account = db.query(models.Account).filter_by(code=ledger.code).first() if ledger else None
    if account is None:
        return
    log_op(
        db, account.id, "update", "ledger_account", ledger_id,
        detail=f"科目编号改造（#164）：{changed}；补建缺失科目：{seeded}",
        operator="user",
    )
