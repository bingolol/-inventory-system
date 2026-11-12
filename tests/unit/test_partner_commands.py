"""客户/供应商唯一性回归：税号同账本唯一、重名创建需确认。"""

import pytest

import models
from database import SessionLocal, init_db, set_maintenance_mode
from commands.base import dispatch
from commands.partner_commands import CreatePartner, UpdatePartner
from errors import BusinessError, ErrorCode


@pytest.fixture(autouse=True)
def _init():
    set_maintenance_mode(True)
    init_db()
    set_maintenance_mode(False)


@pytest.fixture
def command_db():
    """「未提交视图」语义：整条用例共享一个 savepoint 事务，测试里的 commit() 只提交
    savepoint，夹具末尾连同外层事务一起回滚，不向工作区库留下任何行。
    要验证「落库后另一会话/API 可见」，必须另用真提交夹具（tests/integration 的 client）。
    """
    from sqlalchemy.orm import Session
    from database import _request_write_perm
    token = _request_write_perm.set(True)
    engine = SessionLocal.kw["bind"]
    conn = engine.connect()
    trans = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    try:
        from tests.factories import ensure_default_account
        ensure_default_account(s, account_id=1)
        yield s
    finally:
        s.close()
        trans.rollback()
        conn.close()
        _request_write_perm.reset(token)


ACCOUNT_ID = 1
OPERATOR = "test"


def _create(db, name, tax_id="", confirm=False, partner_type="supplier"):
    return dispatch(CreatePartner(
        account_id=ACCOUNT_ID, operator=OPERATOR, partner_type=partner_type,
        name=name, tax_id=tax_id, confirm_duplicate_name=confirm,
    ), db)


class TestPartnerUniqueness:
    def test_tax_id_normalized_and_unique(self, command_db):
        first = _create(command_db, "税号供应商甲", " 91abc000000000001x ")
        command_db.commit()
        assert first.tax_id == "91ABC000000000001X"

        with pytest.raises(BusinessError) as exc:
            _create(command_db, "税号供应商乙", "９１ＡＢＣ０００００００００００１Ｘ")
        assert exc.value.code == ErrorCode.PARTNER_TAX_ID_DUPLICATE
        assert exc.value.data["partner_id"] == first.id
        assert exc.value.data["name"] == "税号供应商甲"

    def test_empty_tax_id_is_not_unique(self, command_db):
        first = _create(command_db, "无税号供应商甲")
        second = _create(command_db, "无税号供应商乙")
        command_db.commit()
        assert first.tax_id == ""
        assert second.tax_id == ""
        assert first.id != second.id

    def test_duplicate_name_requires_confirmation(self, command_db):
        first = _create(command_db, "重名供应商")
        command_db.commit()

        with pytest.raises(BusinessError) as exc:
            _create(command_db, " 重名供应商 ")
        assert exc.value.code == ErrorCode.PARTNER_NAME_SUSPECTED_DUPLICATE
        assert exc.value.data["partner_id"] == first.id

        second = _create(command_db, "重名供应商", confirm=True)
        command_db.commit()
        assert second.id != first.id

    def test_customer_and_supplier_tax_ids_are_scoped_separately(self, command_db):
        """同一税号在供应商表与客户表各自成立：两张独立表互不串。

        主键是各表自增，跨表相等是正常现象，不能拿 id 不相等表达表隔离。
        """
        tax_id = "91320000TEST00001X"
        supplier = _create(command_db, "同名税号供应商", tax_id, partner_type="supplier")
        customer = _create(command_db, "同名税号客户", tax_id, partner_type="customer")
        command_db.commit()
        assert supplier.tax_id == customer.tax_id == tax_id

        # 各自表内按税号都查得到，且查到的就是自己
        assert command_db.query(models.Supplier).filter(
            models.Supplier.account_id == ACCOUNT_ID,
            models.Supplier.tax_id == tax_id,
        ).one().id == supplier.id
        assert command_db.query(models.Customer).filter(
            models.Customer.account_id == ACCOUNT_ID,
            models.Customer.tax_id == tax_id,
        ).one().id == customer.id

        # 隔离不是「两边都没查」：同表内再建同税号仍必须被拒
        with pytest.raises(BusinessError) as exc:
            _create(command_db, "同税号供应商二", tax_id, partner_type="supplier")
        assert exc.value.code == ErrorCode.PARTNER_TAX_ID_DUPLICATE

    def test_update_tax_id_conflict_rejected(self, command_db):
        first = _create(command_db, "更新税号甲", "91320000UPD00001X")
        second = _create(command_db, "更新税号乙", "91320000UPD00002X")
        command_db.commit()

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdatePartner(
                account_id=ACCOUNT_ID, operator=OPERATOR, partner_type="supplier",
                partner_id=second.id, tax_id="91320000UPD00001X",
            ), command_db)
        assert exc.value.code == ErrorCode.PARTNER_TAX_ID_DUPLICATE
        assert exc.value.data["partner_id"] == first.id
