"""符号池行为不变对拍的夹具：建一份覆盖全部科目类型与红冲/备抵/结转的账本。

配合 `scripts/check_sign_pool_diff.py` 使用：本脚本建一份隔离账本，同一份文件由
两棵代码树（改造前后）各读一遍，报表字段逐字段比对。

用法（INVENTORY_WORKSPACE 必须指向隔离目录，不碰 `backend/inventory.db`）：
    INVENTORY_WORKSPACE=<隔离目录> python scripts/seed_sign_pool_fixture.py

只建表与写分录（不跑业务引擎），因为对拍的对象是「报表读侧的定号与取数」，
覆盖维度是科目类型 × 借贷方向 × 期间边界 × 红冲与结转标记，不是业务流程本身。
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "backend"))
sys.path.insert(0, str(_ROOT))

import models  # noqa: E402,F401
import models_finance  # noqa: E402,F401
import models_bank  # noqa: E402,F401
import models_knowledge  # noqa: E402,F401
from database import SessionLocal, get_db_url, init_db, set_maintenance_mode  # noqa: E402
from models import Account  # noqa: E402
from models_finance import (  # noqa: E402
    AccountMove, AccountMoveLine, Ledger, LedgerAccount,
)

# (科目号, 名称, 类型)：覆盖账套清单里全部 10 种 account_type
ACCOUNTS = [
    ("1001", "库存现金", "asset"),
    ("1002", "银行存款", "asset"),
    ("1122", "应收账款", "asset_receivable"),
    ("1123", "预付账款", "asset_prepaid"),
    ("1403", "原材料", "asset"),
    ("1405", "库存商品", "asset"),
    ("1601", "固定资产", "asset"),
    ("1602", "累计折旧", "asset_contra"),
    ("2001", "短期借款", "liability"),
    ("2202", "应付账款", "liability_payable"),
    ("2203", "预收账款", "liability_advance"),
    ("222101", "应交增值税-销项税额", "liability"),
    ("222102", "应交增值税-进项税额", "liability"),
    ("222104", "应交增值税-旧附加税汇总", "liability"),
    ("2241", "其他应付款", "liability"),
    ("2501", "长期借款", "liability"),
    ("3001", "实收资本", "equity"),
    ("4103", "本年利润", "equity"),
    ("6001", "主营业务收入", "income"),
    ("6401", "主营业务成本", "expense"),
    ("6403", "税金及附加", "expense"),
    ("6602", "管理费用", "expense"),
    ("6801", "所得税费用", "expense"),
]

DAY = date(2026, 3, 31)


def _journal(db, ledger_id, name, lines, move_date=DAY, state="posted",
             source_type=None, source_id=None, is_reversal=False):
    """lines: [(科目号, 借, 贷)]，借贷合计相等。"""
    move = AccountMove(ledger_id=ledger_id, name=name, move_type="manual",
                       date_l1=move_date, state=state, is_reversal=is_reversal,
                       source_type=source_type, source_id=source_id)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        account = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == code,
        ).one()
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=account.id,
                               debit_l2=Decimal(debit), credit_l2=Decimal(credit)))
    db.flush()
    return move


def main() -> None:
    init_db()
    engine_url = get_db_url()
    db = SessionLocal()
    # 一次性合成夹具：建账写库走建库同款维护窗口（与 tests/factories.py 建账一致）；
    # 存储层触发器（借贷互斥/非负/不可变）全程在册，不关防线。
    set_maintenance_mode(True)
    try:
        account = Account(id=1, code="abtest", name="符号池对拍账套", type="company",
                          taxpayer_type_l3="general", urban_tax_rate_tier_l3="city")
        db.add(account)
        db.flush()
        ledger = Ledger(name="符号池对拍总账", type="company", code="abtest",
                        taxpayer_type_l3="general")
        db.add(ledger)
        db.flush()
        for code, name, account_type in ACCOUNTS:
            db.add(LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                                 account_type=account_type, is_leaf=True, is_active=True))
        db.flush()
        lid = ledger.id

        # 采购入库 + 进项税（资产借方 / 负债贷方，含应付）
        _journal(db, lid, "采购入库", [
            ("1405", "10000.00", "0"), ("222102", "1300.00", "0"),
            ("2202", "0", "11300.00"),
        ])
        # 销售出库 + 销项税（应收借方 / 收入贷方）
        _journal(db, lid, "销售收入", [
            ("1122", "22600.00", "0"), ("6001", "0", "20000.00"),
            ("222101", "0", "2600.00"),
        ])
        # 结转成本（成本借方 / 库存贷方）
        _journal(db, lid, "结转成本", [("6401", "6000.00", "0"), ("1405", "0", "6000.00")])
        # 费用与预付（费用借方 / 银行贷方；预付借方）
        _journal(db, lid, "管理费用", [
            ("6602", "2500.00", "0"), ("1123", "800.00", "0"), ("1002", "0", "3300.00"),
        ])
        # 固定资产购置 + 折旧（备抵科目在贷方为正）
        _journal(db, lid, "固定资产购置", [("1601", "36000.00", "0"), ("1002", "0", "36000.00")])
        _journal(db, lid, "计提折旧", [("6602", "600.00", "0"), ("1602", "0", "600.00")])
        # 附加税与所得税计提（费用借方 / 负债贷方）
        _journal(db, lid, "税金计提", [
            ("6403", "312.00", "0"), ("6801", "500.00", "0"),
            ("222104", "0", "312.00"), ("2241", "0", "500.00"),
        ])
        # 旧附加税汇总科目余额（走 222104 体检与迁移读到的带号余额）
        _journal(db, lid, "旧附加税归集", [("222104", "100.00", "0"), ("1001", "0", "100.00")])
        # 借款与实收资本（负债/权益贷方余额）
        _journal(db, lid, "借款到账", [("1002", "50000.00", "0"), ("2001", "0", "20000.00"),
                                      ("3001", "0", "30000.00")])
        # 预收账款（负债预收族）
        _journal(db, lid, "客户预收", [("1002", "4000.00", "0"), ("2203", "0", "4000.00")])
        # 销售红冲（反向分录，不是负数金额）：收入与销项税借方、应收贷方
        _journal(db, lid, "销售红冲", [("6001", "1000.00", "0"), ("222101", "130.00", "0"),
                                      ("1122", "0", "1130.00")],
                 move_date=DAY + timedelta(days=5), is_reversal=True)
        # 跨期：期间外一笔（验证 cutoff 与期间过滤没被改动）
        _journal(db, lid, "跨期费用", [("6602", "999.00", "0"), ("1001", "0", "999.00")],
                 move_date=DAY + timedelta(days=45))
        # 草稿凭证（不该进报表）
        _journal(db, lid, "草稿凭证", [("6602", "777.00", "0"), ("1001", "0", "777.00")],
                 state="draft")
        # 损益结转（内部结转来源，报表口径要排除）
        _journal(db, lid, "损益结转", [
            ("6001", "20000.00", "0"), ("6401", "0", "6000.00"),
            ("6602", "0", "3100.00"), ("6403", "0", "312.00"),
            ("6801", "0", "500.00"), ("4103", "0", "10088.00"),
        ], source_type="period_close")

        db.commit()
        moves = db.query(AccountMove).count()
        lines = db.query(AccountMoveLine).count()
        print(f"夹具账本建好：{engine_url} | 凭证 {moves} 张 / 分录 {lines} 行 "
              f"| 截止 {datetime.now():%Y-%m-%d %H:%M:%S}")
    finally:
        set_maintenance_mode(False)
        db.close()


if __name__ == "__main__":
    main()
