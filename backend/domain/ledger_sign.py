"""借贷方向定号的唯一实现 —— 同一规则同时给出 Python 函数与 SQL 片段两个面。

凭证分录行只有借方/贷方两列，要成为报表上的一个数必须先定号。定号只在这里算一次：

- `DEBIT_NORMAL_TYPES` / `CREDIT_NORMAL_TYPES`：科目类型 → 正常余额方向的唯一
  声明表（普通资产、应收、预付、费用归借方；负债族、权益、收入、资产备抵归贷方）。
  AS-01 校验、科目余额引擎都从这里取方向。
- `account_is_debit`：按唯一表判正常余额方向。
- `signed_aml_amount`：分录行按科目正常方向的带号金额（`account_is_debit` 的取用形态）。
- `signed_net`：「借−贷」净值按正常方向翻号——balance_l4 是不分类型的净值折叠
  （负债/权益/收入在库里为负），读接口给正常方向余额时用这一份转换。
- `signed_by_side`：按取数口径定号——报表行有的是按科目余额方向取的，有的是按
  借方发生额或贷方发生额取的，口径由调用点声明，符号算法仍然只有这一份。
- `SIGNED_AMOUNT_CASE_SQL`：同一条规则的 SQL 面，由 `signed_amount_case_sql` 从
  唯一表生成。SQLite 生成列不能引用其它表的列，跨表（分录行 × 科目类型）定号
  只能落在视图上；视图 `v_account_move_lines_signed` 的 `signed_amount` 列由这段
  SQL 建成，定义在 `migrations/signed_ledger_view.py`。

两面同逻辑由 `tests/guard` 的符号池判据（定号算式不得在别处出现）与视图对拍用例
（按科目类型词汇表逐一对比 Python 判定与视图实际产出的符号）共同守住。
"""

from __future__ import annotations

from decimal import Decimal

# 科目类型 → 正常余额方向的唯一声明表。词汇表之外的类型（含 NULL/空串）一律
# 贷方为正，不顺着 asset 前缀沾光；账套词汇表必须被两集合穷尽，由
# tests/unit/test_ledger_sign_pool_t5.py 的冻结用例钉住。
DEBIT_NORMAL_TYPES = frozenset({"asset", "asset_receivable", "asset_prepaid", "expense"})
CREDIT_NORMAL_TYPES = frozenset({
    "liability", "liability_payable", "liability_advance",
    "equity", "income", "asset_contra",  # 备抵：累计折旧 1602、累计摊销 1702
})


def account_is_debit(account_type: str | None) -> bool:
    """按唯一表判断科目类型的正常余额方向；表外类型一律贷方为正。"""
    return account_type in DEBIT_NORMAL_TYPES


def signed_aml_amount(debit: Decimal, credit: Decimal, account_type: str | None) -> Decimal:
    """凭证行按科目正常方向的带号金额。"""
    return debit - credit if account_is_debit(account_type) else credit - debit


def signed_net(net_value: Decimal, account_type: str | None) -> Decimal:
    """「借−贷」净值按科目正常方向翻号：借方为正原样返回，贷方为正取相反数。"""
    return net_value if account_is_debit(account_type) else -net_value


def signed_by_side(debit: Decimal, credit: Decimal, side: str) -> Decimal:
    """按取数口径定号：net/credit_net/debit/credit。"""
    if side == 'net':
        return debit - credit
    if side == 'credit_net':
        return credit - debit
    return debit - credit if side == 'debit' else credit - debit


# SQL 面：从唯一表生成，与 Python 判定同口径的三条对齐说明——
# 1. IN 白名单比较大小写敏感（SQLite 文本比较 BINARY 排序，列未声明 COLLATE），
#    与 `in frozenset` 一致；
# 2. account_type 为 NULL 时 `IN` 结果为 NULL、不落 THEN，空串不命中白名单，
#    两者都落 ELSE（贷方为正），与 `account_type in DEBIT_NORMAL_TYPES` 为 False 一致；
# 3. 借贷两列各自 COALESCE，对齐既有 `coalesce(sum(debit_l2), 0)` 聚合口径
#    （SQL 的 SUM 跳过 NULL；不补这层，NULL 行会整行从合计里消失）。
def signed_amount_case_sql(debit_types: frozenset[str] = DEBIT_NORMAL_TYPES) -> str:
    """从借方为正的类型集合生成定号 CASE；默认参数即当前唯一表。

    类型集合显式入参只服务对拍反证：换一份集合生成片段，证明对拍真会翻红。
    """
    whitelist = ", ".join(f"'{t}'" for t in sorted(debit_types))
    return (
        "CASE "
        f"WHEN account_type IN ({whitelist}) "
        "THEN COALESCE(debit_l2, 0) - COALESCE(credit_l2, 0) "
        "ELSE COALESCE(credit_l2, 0) - COALESCE(debit_l2, 0) "
        "END"
    )


SIGNED_AMOUNT_CASE_SQL = signed_amount_case_sql()
