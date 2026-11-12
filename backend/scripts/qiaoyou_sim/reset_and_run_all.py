"""一键重置 + 重跑 + 月结

用法: python -m scripts.qiaoyou_sim.reset_and_run_all --yes

本脚本第一步删库且不可恢复，所以只在「独立模拟工作区」里允许运行：
必须显式设置 INVENTORY_WORKSPACE，目录名要含 test/tmp/sim，且不得落在仓库内；
删库前还要 --yes 或交互式确认。口令从 QIAOYOU_ADMIN_PASSWORD 读，不落源码不打印。
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import shutil
from datetime import datetime, date
from decimal import Decimal
from pathlib import Path

from database import SessionLocal, set_maintenance_mode, init_db, DB_PATH
import models
from uow import unit_of_work


ACCOUNT_ID = 1
ADMIN_USERNAME = "admin"

# 独立模拟工作区的目录名标记；缺了它就可能落在真实账本上
SAFE_WORKSPACE_TOKENS = ("test", "tmp", "sim")
GUARD_PREFIX = "[#198 工作区护栏] 拒绝运行："


def _refuse(reason: str):
    raise SystemExit(GUARD_PREFIX + reason)


def assert_safe_workspace() -> Path:
    """删库前的工作区校验：只接受指向独立模拟目录的 INVENTORY_WORKSPACE。"""
    raw = os.environ.get("INVENTORY_WORKSPACE")
    if not raw:
        _refuse("未设置 INVENTORY_WORKSPACE。开发模式下工作区默认落在 backend/，"
                "本脚本会删掉那里的 inventory.db（真实账本）。请把 INVENTORY_WORKSPACE "
                f"指向独立的 {'/'.join(SAFE_WORKSPACE_TOKENS)} 目录后重跑。")
    root = Path(raw).resolve()
    script_dir = Path(os.path.dirname(os.path.abspath(__file__)))
    repo_root = script_dir.parents[2]
    if root == repo_root or repo_root in root.parents:
        _refuse(f"工作区 {root} 位于仓库目录内，仓库里的 backend/inventory.db 是真实账本。")
    if not any(token in str(root).lower() for token in SAFE_WORKSPACE_TOKENS):
        _refuse(f"工作区 {root} 的目录名不含 {'/'.join(SAFE_WORKSPACE_TOKENS)} 之一，"
                "无法确认是独立模拟目录。")
    return root


def confirm_destructive(assume_yes: bool) -> None:
    """删库二次确认：--yes 显式放行，否则只接受交互式 y。"""
    if assume_yes:
        return
    if not sys.stdin.isatty():
        _refuse("非交互环境必须显式传 --yes 才允许删库。")
        return
    answer = input(f"将删除工作区数据库 {DB_PATH}，不可恢复。确认继续？[y/N] ").strip().lower()
    if answer != "y":
        _refuse("未确认删库操作。")


def reset_database():
    """[1] 删除数据库 → [2] 初始化"""
    assert_safe_workspace()
    print("[1/6] 删除数据库:", DB_PATH)
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
        print("  已删除")
    else:
        print("  不存在，跳过")

    print("[2/6] 初始化数据库（建表 + 触发器 + 自动迁移）")
    init_db()
    print("  init_db 完成")


def create_account_and_admin():
    """[3] 创建账本 + admin 用户 + 初始 TaxpayerTypeHistory"""
    admin_password = os.environ.get("QIAOYOU_ADMIN_PASSWORD")
    if not admin_password:
        _refuse("未设置 QIAOYOU_ADMIN_PASSWORD：不给模拟账本写死口令，也不打印口令。")
    print("[3/6] 创建账本 + admin 用户")
    set_maintenance_mode(True)
    db = SessionLocal()
    try:
        # 创建账本（巧游电子科技，小规模纳税人）
        acc = models.Account(
            name="巧游电子科技",
            type="company",
            code="qiaoyou",
            taxpayer_type_l3="small_scale",
            urban_tax_rate_tier_l3="city",
            surcharge_halved_l3=True,  # 小型微利企业，附加税减半
        )
        db.add(acc)
        db.flush()
        print(f"  账本创建: id={acc.id}, code=qiaoyou, taxpayer=small_scale")

        # 写初始纳税人类型历史记录（早于业务起始月，确保回溯查询能命中 small_scale）
        try:
            db.add(models.TaxpayerTypeHistory(
                account_id=acc.id,
                taxpayer_type_l3="small_scale",
                effective_period="2025-01",
                is_initial=True,
            ))
            db.flush()
            print(f"  初始 TaxpayerTypeHistory: small_scale (effective_period=2025-01)")
        except AttributeError:
            print("  [警告] TaxpayerTypeHistory 模型不存在，跳过初始历史记录")

        # admin 用户（使用 pbkdf2 哈希，与 auth 模块一致）
        import hashlib, secrets
        salt = secrets.token_hex(16)
        pwd_hash = hashlib.pbkdf2_hmac('sha256', admin_password.encode(), salt.encode(), 100000).hex()
        admin = models.User(
            username=ADMIN_USERNAME,
            password_hash=pwd_hash,
            password_salt=salt,
            account_id=acc.id,
            role="admin",
            is_active=True,
            failed_login_count=0,
            must_change_password=False,
        )
        db.add(admin)
        db.flush()
        print(f"  {ADMIN_USERNAME} 用户已创建（口令取自 QIAOYOU_ADMIN_PASSWORD，不回显）")

        db.commit()
    finally:
        db.close()
        set_maintenance_mode(False)


def run_simulation():
    """[4] 跑业务模拟（7阶段）"""
    print("\n[4/6] 跑业务模拟（7阶段）")
    set_maintenance_mode(True)
    db = SessionLocal()
    try:
        from .helpers import setup_basic_data, PRODUCTS, CUSTOMERS, SUPPLIERS, BANK_ACCOUNT_ID
        from .period_dec_2025 import step2_dec_2025
        from .period_jan_feb_2026 import step3_jan_feb_2026
        from .period_mar_2026 import step4_mar_2026
        from .period_apr_2026 import step5_apr_2026
        from .period_may_2026 import step6_may_2026
        from .period_jun_2026 import step7_jun_2026

        # 阶段1：基础数据
        print("\n=== 阶段 1：建基础数据 ===")
        setup_basic_data(db, ACCOUNT_ID)
        print(f"[阶段1] 商品: {len(PRODUCTS)}")
        print(f"[阶段1] 客户: {len(CUSTOMERS)}")
        print(f"[阶段1] 供应商: {len(SUPPLIERS)}")
        print(f"[阶段1] 银行账户: id={BANK_ACCOUNT_ID}")

        # 阶段2-7
        step2_dec_2025(db, ACCOUNT_ID)

        # 2025-12 业务完成后，创建 OpeningBalance 作为 2026 年期初
        # 2025-12 银行业务：收款2000 + 利息0.01 - 手续费72.80 = 净1927.21
        # 月结（附加税/所得税/损益结转）不涉及 1002，所以现在读 = 2025-12-31 期末余额
        from models_finance import Ledger
        from crud.finance._ledger_helpers import _bal
        from account_codes import BANK_DEPOSITS
        acc = db.query(models.Account).filter(models.Account.id == ACCOUNT_ID).first()
        ledger = db.query(Ledger).filter(Ledger.code == acc.code).first()
        bank_bal = _bal(db, ledger, BANK_DEPOSITS, datetime(2025, 12, 31, 23, 59, 59))
        ob = models.OpeningBalance(
            account_id=ACCOUNT_ID,
            date_l1=date(2025, 12, 31),
            bank_balance_l1=bank_bal,
        )
        db.add(ob)
        db.flush()
        print(f"[阶段2后] 创建 OpeningBalance: date=2025-12-31, bank_balance={bank_bal}")

        step3_jan_feb_2026(db, ACCOUNT_ID)
        step4_mar_2026(db, ACCOUNT_ID)
        step5_apr_2026(db, ACCOUNT_ID)
        step6_may_2026(db, ACCOUNT_ID)
        step7_jun_2026(db, ACCOUNT_ID)

        print("\n[完成] 全部阶段 1-7 执行完毕")
        db.commit()
    finally:
        db.close()
        set_maintenance_mode(False)


def run_declarations():
    """[5] 提交 VAT 声明 + 附加税声明（输入层）

    发票是销项税真相源（BR-1, BR-27），附加税是用户输入（BR-5）。
    声明必须在月结前提交，使总账 222103/222110 等科目有正确余额。
    """
    print("\n[5/7] 提交 VAT + 附加税声明")
    from .run_declarations_and_validate import submit_declarations
    submit_declarations()


def run_month_close():
    """[6] 月结 2025-12 ~ 2026-06"""
    print("\n[6/7] 月结 2025-12 ~ 2026-06")
    set_maintenance_mode(True)
    db = SessionLocal()
    try:
        from engine_tax import TaxAccrualEngine
        from engine_period_close import PeriodCloseEngine
        from commands.fixed_asset_commands import BatchDepreciateFixedAssets
        from commands.base import dispatch

        periods = ["2025-12", "2026-01", "2026-02", "2026-03",
                   "2026-04", "2026-05", "2026-06"]

        for period in periods:
            print(f"\n=== 月结 {period} ===")

            # 1. 批量折旧
            with unit_of_work(db):
                dispatch(BatchDepreciateFixedAssets(
                    account_id=ACCOUNT_ID,
                    operator="sim",
                    period=period,
                ), db)
            db.flush()

            # 2. 税务计提
            with unit_of_work(db):
                engine = TaxAccrualEngine(db)
                result = engine.execute(ACCOUNT_ID, period)
                print(f"  状态: {result.get('status')}")
                if result.get("lines"):
                    print(f"  明细: {'; '.join(result['lines'])}")
                print(f"  累计利润: {result.get('cumulative_profit', 0):.2f}")

            # 3. 期间损益结转
            with unit_of_work(db):
                close_engine = PeriodCloseEngine(db)
                close_result = close_engine.execute(ACCOUNT_ID, period, force=False)
                if close_result.get("status") == "ok":
                    print(f"  损益结转: 收入={close_result['total_revenue_l1']:.2f} "
                          f"费用={close_result['total_expense']:.2f} "
                          f"净利润={close_result['net_profit']:.2f}")
                else:
                    print(f"  损益结转: {close_result.get('msg', 'skipped')}")

            db.commit()
            print(f"[{period}] 月结成功")

    finally:
        db.close()
        set_maintenance_mode(False)


def run_compare_report():
    """[7] 对照分析报告"""
    print("\n[7/7] 对照分析报告")
    from .compare_report import main as compare_main
    compare_main()


def main():
    assume_yes = "--yes" in sys.argv[1:]
    print("=" * 80)
    print("  巧游电子科技 — 一键重置 + 重跑 + 声明 + 月结 + 对照分析")
    print("=" * 80)

    assert_safe_workspace()
    confirm_destructive(assume_yes)

    reset_database()
    create_account_and_admin()
    run_simulation()
    run_declarations()
    run_month_close()
    run_compare_report()

    print("\n" + "=" * 80)
    print("  全流程完成")
    print("=" * 80)


if __name__ == "__main__":
    main()
