"""测试账本自举：确保当前库里有账本与已确认的身份基线（#124 候选 3）。

所有函数都在**调用时**解析 `database.SessionLocal`：测试层会在收集期把
`database._engine` / `database.SessionLocal` 换到各自的临时库，导入期绑定或
导入期快照的会话工厂会指向换库前的那一份，造数与断言就落在两个库上。

放在 test_support 包而不是 conftest：`from conftest import ...` 在多层测试同进程
合跑时会解析到别的层的 conftest（同名模块先入 sys.modules 者胜），拿到错误实现。
"""
import database
from models import Account, TaxpayerTypeHistory
from models_finance import LedgerAccount
from enums import TaxpayerType


def ensure_account_identity() -> None:
    """确保当前库里有账本且带已确认的身份基线（幂等）。调用方须在夹具体内执行。"""
    from commands.account_commands import bootstrap_first_account
    from errors import BusinessError, ErrorCode
    from finance_integration import CHART_OF_ACCOUNTS, get_existing_ledger
    from services.taxpayer_history import INITIAL_IDENTITY_BASELINE_DATE, resolve_identity_record
    from workspace import get_test_run_id

    if not get_test_run_id():
        raise RuntimeError("账本夹具只允许在独占合成工作区执行")
    db = database.SessionLocal()
    try:
        account = db.query(Account).first()
        if account is None:
            # 只有真正空的合成库走正式首启：同时建立已确认身份、
            # 永久 UID 绑定总账及标准零余额科目，不再按显示 code 造假总账。
            bootstrap_first_account(db, TaxpayerType.SMALL_SCALE, "city")
            db.commit()
        else:
            # 已存在账本不是首启。仅验证真实归属和完整科目，不给历史库
            # 补绑 UID、重建科目或补一份猜测身份历史。
            ledger = get_existing_ledger(db, account.id)
            if ledger is None:
                raise BusinessError(code=ErrorCode.LEDGER_NOT_INITIALIZED)
            actual_codes = {row.code for row in db.query(LedgerAccount.code).filter_by(ledger_id=ledger.id)}
            if not {code for code, _, _ in CHART_OF_ACCOUNTS} <= actual_codes:
                raise BusinessError(code=ErrorCode.LEDGER_NOT_INITIALIZED)
            # 仍保证原夹具承诺的早期身份窗口，但必须由实际有效身份记录证明。
            resolve_identity_record(db, account, INITIAL_IDENTITY_BASELINE_DATE)
            initial = db.query(TaxpayerTypeHistory).filter_by(
                account_id=account.id, is_initial=True, superseded_by_id=None,
            ).all()
            if (len(initial) != 1 or initial[0].effective_date is None
                    or initial[0].effective_date > INITIAL_IDENTITY_BASELINE_DATE):
                raise BusinessError(code=ErrorCode.TAXPAYER_HISTORY_INCOMPLETE, data={
                    "account_id": account.id,
                    "period": INITIAL_IDENTITY_BASELINE_DATE.strftime("%Y-%m"),
                })
            resolved = resolve_identity_record(db, account, initial[0].effective_date)
            if resolved["record_id"] != initial[0].id:
                raise BusinessError(code=ErrorCode.TAXPAYER_HISTORY_INCOMPLETE, data={
                    "account_id": account.id,
                    "period": INITIAL_IDENTITY_BASELINE_DATE.strftime("%Y-%m"),
                })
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
