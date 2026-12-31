"""测试账本自举：确保当前库里有账本与已确认的身份基线（#124 候选 3）。

所有函数都在**调用时**解析 `database.SessionLocal`：测试层会在收集期把
`database._engine` / `database.SessionLocal` 换到各自的临时库，导入期绑定或
导入期快照的会话工厂会指向换库前的那一份，造数与断言就落在两个库上。

放在 test_support 包而不是 conftest：`from conftest import ...` 在多层测试同进程
合跑时会解析到别的层的 conftest（同名模块先入 sys.modules 者胜），拿到错误实现。
"""
from datetime import date, datetime

import database
from models import Account, TaxpayerTypeHistory
from models_finance import Ledger
from crud.base import create_account


def ensure_account_identity() -> None:
    """确保当前库里有账本且带已确认的身份基线（幂等）。调用方须在夹具体内执行。"""
    db = database.SessionLocal()
    try:
        account = db.query(Account).first()
        if not account:
            create_account(db, name="测试账本", code="test", type="company",
                           initial_effective_date=date(2025, 12, 1),
                           urban_tax_rate_tier="city")
            account = db.query(Account).first()
        # 账套基线带空账本：报表族读侧缺口检查（#284）按「账套存在但无 ledger」
        # 显式报 409，而看板等 HTTP 消费者读 BS 的契约是 200 键齐全——无 ledger
        # 与空 ledger 在 BS 响应形状上一致（全 0 键齐），写链发现 ledger 已存在
        # 会按科目表自动补齐 LedgerAccount，业务用例不受影响。
        if db.query(Ledger).filter(Ledger.code == account.code).first() is None:
            db.add(Ledger(code=account.code, name=account.name,
                          type=account.type or "company",
                          taxpayer_type_l3=account.taxpayer_type_l3 or "small_scale"))
            db.flush()
        baseline = db.query(TaxpayerTypeHistory).filter(
            TaxpayerTypeHistory.account_id == account.id,
            TaxpayerTypeHistory.effective_date <= date(2025, 12, 1),
            TaxpayerTypeHistory.confirmation_status == "confirmed",
        ).first()
        if not baseline:
            db.add(TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3=account.taxpayer_type_l3 or "small_scale",
                effective_period="2025-12", effective_date=date(2025, 12, 1),
                basis="测试基线", confirmation_status="confirmed",
                confirmed_at=datetime(2026, 1, 1),
            is_initial=False,
            ))
        db.commit()
    finally:
        db.close()


def current_account_id() -> int:
    """在「app 调用时所使用的同一份会话工厂」里确保账本身份并取其 ID。

    调用时属性查找 `database.SessionLocal` 与 `database.get_db()` 的解析规则一致，
    无论哪一层 conftest 先或后把全局换库，造数写入、身份基线与直读断言都落在同一个库。
    """
    from database import set_maintenance_mode
    set_maintenance_mode(True)
    try:
        ensure_account_identity()
    finally:
        set_maintenance_mode(False)
    db = database.SessionLocal()
    try:
        account = db.query(Account).first()
        assert account, "e2e 自举失败：当前测试库里没有任何账本"
        return account.id
    finally:
        db.close()

def initialize_test_chart(db, account_id):
    """只在独立测试库显式初始化指定合成账的标准科目，保留夹具自设科目。"""
    from workspace import get_test_run_id
    from finance_integration import _initialize_empty_ledger_chart

    assert get_test_run_id()
    db.flush()
    account = db.get(Account, account_id)
    assert account is not None
    ledger_id = _initialize_empty_ledger_chart(db, account)
    db.flush()
    return ledger_id
