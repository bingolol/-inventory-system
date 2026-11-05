"""带号分录行视图 —— 借贷定号规则（domain/ledger_sign）的 SQL 面。

SQLite 的生成列不能引用其它表的列，跨表定号（分录行 × 科目类型）只能落在视图上。
signed_amount 的 CASE 直接引用 domain.ledger_sign.SIGNED_AMOUNT_CASE_SQL，
不在这里重写：定号规则在 Python 与 SQL 两面各算一遍，就是"只修一个"的成因。
两面是否同逻辑由 tests/guard 的符号池判据与视图对拍用例钉住。
"""
from sqlalchemy import event, text

from domain.ledger_sign import SIGNED_AMOUNT_CASE_SQL

VIEW_NAME = "v_account_move_lines_signed"

_CREATE_VIEW_SQL = (
    "CREATE VIEW " + VIEW_NAME + " AS "
    "SELECT aml.id AS aml_id, "
    "aml.move_id AS move_id, "
    "aml.ledger_account_id AS ledger_account_id, "
    "la.code AS account_code, "
    "la.name AS account_name, "
    "la.account_type AS account_type, "
    "aml.debit_l2 AS debit_l2, "
    "aml.credit_l2 AS credit_l2, "
    + SIGNED_AMOUNT_CASE_SQL + " AS signed_amount "
    "FROM account_move_lines aml "
    "JOIN ledger_accounts la ON la.id = aml.ledger_account_id"
)

# 按科目取带号余额：绑科目主键，聚合口径与 coalesce(sum(...), 0) 一致
# （无分录行时合计为空，空集净额是 0）。
SIGNED_BALANCE_SQL = (
    "SELECT COALESCE(SUM(signed_amount), 0) FROM " + VIEW_NAME
    + " WHERE ledger_account_id = :ledger_account_id"
)


def _installed_sql(connection):
    """库里现有的视图定义文本；没有该视图时返回 None。"""
    return connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = :name"),
        {"name": VIEW_NAME},
    ).scalar()


def _is_current(installed):
    if installed is None:
        return False
    # 比对忽略换行与缩进：SQLite 原样存 DDL 文本，代码里的拼接断行不该被当成漂移
    return " ".join(installed.split()) == " ".join(_CREATE_VIEW_SQL.split())


def ensure_view(connection):
    """视图缺失或定义与代码不一致时才重建。

    非维护模式下引擎拦住一切 DDL，所以这里必须像 create_all 一样先看现状再决定建不建；
    代码改过定号 CASE 后库里的旧文本不再相等，重建照样发生，定义不会赖着不走。
    """
    if _is_current(_installed_sql(connection)):
        return
    connection.execute(text("DROP VIEW IF EXISTS " + VIEW_NAME))
    connection.execute(text(_CREATE_VIEW_SQL))


def register_metadata(metadata):
    """把建视图挂到 create_all，生产建库与测试建库共用同一条 DDL 路径。"""

    @event.listens_for(metadata, "after_create")
    def _after_create(target, connection, **kw):
        ensure_view(connection)
