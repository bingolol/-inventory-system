"""跨单据独立核对只读接口。"""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from account_dep import get_account_id
from commands.reconciliation_summary import build_reconciliation_summary
from database import get_db
from lineage import reads
from models import BankAccount, Inventory
from services.correction_flow import (
    build_correction_list,
    preview_correction,
    recheck_correction,
)
from services.history_replay import replay_history
from services.independent_reconciliation import reconcile

router = APIRouter()


@router.get("/independent-reconciliation")
@reads(Inventory.quantity_l4)
@reads(Inventory.average_cost_l4)
@reads(Inventory.total_value_l4)
@reads(BankAccount.balance_l4)
def independent_reconciliation(
    as_of: Optional[date] = Query(default=None, description="截止日期 YYYY-MM-DD；不传按当前全量核对"),
    start_date: Optional[date] = Query(
        default=None,
        description="现金流核对开始日期 YYYY-MM-DD；仅作用于现金流分项，不传从最早业务日期起",
    ),
    end_date: Optional[date] = Query(
        default=None,
        description="现金流核对结束日期 YYYY-MM-DD；仅作用于现金流分项，不传按截止日或当天",
    ),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """跨单据独立核对（只读）。

    出口层读取库存明细与银行账户的 L4 缓存快照后交给服务层，服务层不直接读 L4 列。
    按截止日期核对时缓存是当前值，不参与历史口径比较。
    start_date/end_date 只限定现金流分项的核对期间，其余分项仍按 as_of/全量核对。
    """
    inventory_snapshot = None
    bank_balance_snapshot = None
    if as_of is None:
        inv_rows = db.query(Inventory).filter(Inventory.account_id == account_id).all()
        inventory_snapshot = {
            row.product_id: {
                "quantity": row.quantity_l4,
                "average_cost": row.average_cost_l4,
                "total_value": row.total_value_l4,
            }
            for row in inv_rows
        }
        bank_rows = db.query(BankAccount).filter(BankAccount.account_id == account_id).all()
        bank_balance_snapshot = {row.id: row.balance_l4 for row in bank_rows}
    return reconcile(
        db, account_id, as_of=as_of,
        inventory_snapshot=inventory_snapshot,
        bank_balance_snapshot=bank_balance_snapshot,
        cash_flow_start=start_date,
        cash_flow_end=end_date,
    )


@router.get("/reconciliation-summary")
def reconciliation_summary(
    date: Optional[date] = Query(
        default=None, description="核对截止日期 YYYY-MM-DD；不传按当前全量核对"),
    period: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="月结核对所属期 YYYY-MM；不传按截止日期所在月",
    ),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """核对结果（只读）：报表页、月结预览与助手共用同一份。

    四行分项：资产负债表等式（保留原判断与接口字段，有边界说明，self_evident
    不计入独立验证）、业务核对（四态：本次已核范围相符/有差异/待核/未运行，
    有差异与待核可同时存在，带覆盖范围与跳过原因）、银行对账（未建调节表显示
    未对账）、月结（能否结账与阻断原因）。只用于说明、定位和阻断，不改报表原值。
    """
    return build_reconciliation_summary(db, account_id, as_of_date=date, period=period)


@router.get("/history-replay")
def history_replay(
    start_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="回放开始月份 YYYY-MM；不传从最早业务月份起",
    ),
    end_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="回放结束月份 YYYY-MM；不传到最晚业务月份",
    ),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """历史只读清单（按月份回放）。

    从最早业务月份起逐月以当月末为截止日重放独立核对，输出可限定起止月份；
    差异按原单定位首次异常并区分当期新增、历史结转与已更正；
    每月比较期初、发生额与期末，不把后续月份退款或更正倒算到上月；清单只读。
    """
    return replay_history(
        db, account_id, start_month=start_month, end_month=end_month,
    )


@router.get("/correction-list")
def correction_list(
    start_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="清单开始月份 YYYY-MM；不传从最早业务月份起",
    ),
    end_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="清单结束月份 YYYY-MM；不传到最晚业务月份",
    ),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """更正只读清单：逐项可追溯到原单、行、流水与凭证，并登记正式业务接口。

    清单只读，不自动更正；缺失记录明确标未找到、不发假链接。
    """
    return build_correction_list(
        db, account_id, start_month=start_month, end_month=end_month,
    )


@router.get("/correction-preview")
def correction_preview(
    anomaly_key: str = Query(min_length=1, description="更正清单中的差异项 key"),
    correction_date: Optional[date] = Query(
        default=None,
        description="计划更正日期 YYYY-MM-DD；原单日期入账的接口可不传，系统不自动改日期",
    ),
    end_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="影响预览截止月份 YYYY-MM；不传到最晚业务月份",
    ),
    formal_kind: Optional[str] = Query(
        default=None,
        description="指定预览的正式接口类型（清单 formal_interfaces[].kind）；不传按首个可用接口",
    ),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """更正前后影响预览（只读）。

    只预览本差异项归零与受影响月份范围，不模拟写入；已结账月份不直接回写，
    不自动改日期、不自动添加平账分录；真实更正经用户确认后走登记的正式业务接口。
    """
    return preview_correction(
        db, account_id, anomaly_key=anomaly_key,
        correction_date=correction_date, end_month=end_month,
        formal_kind=formal_kind,
    )


@router.get("/correction-recheck")
def correction_recheck(
    anomaly_key: str = Query(min_length=1, description="更正清单中的差异项 key"),
    correction_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="更正入账月份 YYYY-MM；不传按已更正月份或首次异常月份",
    ),
    start_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="回放开始月份 YYYY-MM；不传从最早业务月份起",
    ),
    end_month: Optional[str] = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="复核截止月份 YYYY-MM；不传到最晚业务月份",
    ),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """更正后复核受影响的后续月份（只读）：列出清除情况与剩余差异。"""
    return recheck_correction(
        db, account_id, anomaly_key=anomaly_key,
        correction_month=correction_month, start_month=start_month,
        end_month=end_month,
    )
