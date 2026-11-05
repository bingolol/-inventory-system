"""借贷方向定号的唯一实现 —— 同一规则同时给出 Python 函数与 SQL 片段两个面。

凭证分录行只有借方/贷方两列，要成为报表上的一个数必须先定号。定号只在这里算一次：

- `account_is_debit`：按科目类型判正常余额方向。
- `signed_aml_amount`：分录行按科目正常方向的带号金额（`account_is_debit` 的取用形态）。
- `signed_by_side`：按取数口径定号——报表行有的是按科目余额方向取的，有的是按
  借方发生额或贷方发生额取的，口径由调用点声明，符号算法仍然只有这一份。
- `SIGNED_AMOUNT_CASE_SQL`：同一条规则的 SQL 面。SQLite 生成列不能引用其它表的列，
  跨表（分录行 × 科目类型）定号只能落在视图上；视图 `v_account_move_lines_signed`
  的 `signed_amount` 列由这段 SQL 建成，定义在 `migrations/signed_ledger_view.py`。

两面同逻辑由 `tests/guard` 的符号池判据（定号算式不得在别处出现）与视图对拍用例
（按科目类型词汇表逐一对比 Python 判定与视图实际产出的符号）共同守住。
"""

from decimal import Decimal

# 正常余额在借方的科目类型：asset 前缀（含 asset_receivable / asset_prepaid），
# 但备抵科目 asset_contra（累计折旧 1602、累计摊销 1702）在贷方为正，显式排除。
DEBIT_NORMAL_TYPE_PREFIX = "asset"
ASSET_CONTRA_TYPE = "asset_contra"


def account_is_debit(account_type: str | None) -> bool:
    """按科目类型判断正常余额方向；累计折旧等备抵科目仍在贷方为正。"""
    if not account_type:
        return False
    return account_type.startswith(DEBIT_NORMAL_TYPE_PREFIX) and account_type != ASSET_CONTRA_TYPE


def signed_aml_amount(debit: Decimal, credit: Decimal, account_type: str | None) -> Decimal:
    """凭证行按科目正常方向的带号金额。"""
    return debit - credit if account_is_debit(account_type) else credit - debit


def signed_by_side(debit: Decimal, credit: Decimal, side: str) -> Decimal:
    """按取数口径定号：net/credit_net/debit/credit。"""
    if side == 'net':
        return debit - credit
    if side == 'credit_net':
        return credit - debit
    return debit - credit if side == 'debit' else credit - debit


# SQL 面：与 account_is_debit 逐字同逻辑的三条对齐说明——
# 1. substr 比较用 BINARY 排序，和 str.startswith 一样大小写敏感；
# 2. account_type 为 NULL 或空串时 WHEN 不成立，落 ELSE（贷方为正），与
#    `if not account_type: return False` 一致；
# 3. 借贷两列各自 COALESCE，对齐既有 `coalesce(sum(debit_l2), 0)` 聚合口径
#    （SQL 的 SUM 跳过 NULL；不补这层，NULL 行会整行从合计里消失）。
SIGNED_AMOUNT_CASE_SQL = (
    "CASE "
    f"WHEN substr(account_type, 1, {len(DEBIT_NORMAL_TYPE_PREFIX)}) = "
    f"'{DEBIT_NORMAL_TYPE_PREFIX}' "
    f"AND account_type <> '{ASSET_CONTRA_TYPE}' "
    "THEN COALESCE(debit_l2, 0) - COALESCE(credit_l2, 0) "
    "ELSE COALESCE(credit_l2, 0) - COALESCE(debit_l2, 0) "
    "END"
)
