"""双保险安全方案 - 权限拦截单元测试"""
import pytest
from sqlalchemy import text, create_engine, event
from sqlalchemy.orm import sessionmaker
from database import Base, SecureSession, _guard_execute


@pytest.fixture(autouse=True)
def reset_security_state():
    """每个安全测试前强制重置全局维护模式与写令牌，避免被其他模块污染"""
    from database import set_maintenance_mode, _request_write_perm
    set_maintenance_mode(False)
    _request_write_perm.set(False)
    yield
    set_maintenance_mode(False)
    _request_write_perm.set(False)


@pytest.fixture
def secure_db():
    """专用 fixture：为安全测试创建 in-memory 引擎 + SecureSession，不能复用共享 fixture。"""
    import database
    from database import set_maintenance_mode
    import models  # noqa: F401
    import models_finance  # noqa: F401
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    event.listen(engine, 'before_execute', _guard_execute)
    set_maintenance_mode(True)
    Base.metadata.create_all(bind=engine)
    set_maintenance_mode(False)
    Session = sessionmaker(class_=SecureSession, bind=engine)
    session = Session()
    yield session
    set_maintenance_mode(True)
    session.close()


class TestWriteToken:
    """1.3 有令牌放行 ORM add"""

    def test_orm_add_with_token_allowed(self, secure_db):
        from database import _request_write_perm
        from models import Product, Account
        token = _request_write_perm.set(True)
        acc = Account(name="test", type="company", code="test", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
        secure_db.add(acc)
        secure_db.flush()
        p = Product(name="token-test", account_id=acc.id, sku="TOKEN-TEST",
                    purchase_price_l3=10, sale_price_l3=20, unit="个", track_inventory_l3=True)
        secure_db.add(p)
        secure_db.commit()
        assert acc.id is not None
        assert secure_db.query(Product).count() == 1
        _request_write_perm.reset(token)


class TestRawDML:
    """1.4~1.6 text() DML + CTE 拦截"""

    @pytest.fixture(autouse=True)
    def no_maintenance(self):
        from database import set_maintenance_mode
        set_maintenance_mode(False)

    def test_text_delete_without_token_blocked(self, secure_db):
        from errors import BusinessError
        with pytest.raises(BusinessError, match="直接写"):
            secure_db.execute(text("DELETE FROM products WHERE 1=0"))
            secure_db.commit()

    def test_text_insert_without_token_blocked(self, secure_db):
        from errors import BusinessError
        with pytest.raises(BusinessError, match="直接写"):
            secure_db.execute(text("INSERT INTO products (name) VALUES ('x')"))
            secure_db.commit()

    def test_text_update_without_token_blocked(self, secure_db):
        from errors import BusinessError
        with pytest.raises(BusinessError, match="直接写"):
            secure_db.execute(text("UPDATE products SET name='x' WHERE 1=0"))
            secure_db.commit()

    def test_text_replace_without_token_blocked(self, secure_db):
        from errors import BusinessError
        with pytest.raises(BusinessError, match="直接写"):
            secure_db.execute(text("REPLACE INTO products (id, name) VALUES (999, 'x')"))
            secure_db.commit()

    def test_cte_with_delete_blocked(self, secure_db):
        from errors import BusinessError
        from database import set_maintenance_mode
        set_maintenance_mode(False)
        with pytest.raises(BusinessError, match="CTE"):
            secure_db.execute(text("WITH d AS (DELETE FROM products WHERE id=1) SELECT * FROM d"))
            secure_db.commit()


class TestDDL:
    """1.7~1.8 DDL 红线 + 表名误杀防护"""

    def test_drop_table_blocked(self, secure_db):
        from errors import BusinessError
        with pytest.raises(BusinessError, match="DDL"):
            secure_db.execute(text("DROP TABLE IF EXISTS products"))
            secure_db.commit()

    def test_alter_table_blocked(self, secure_db):
        from errors import BusinessError
        with pytest.raises(BusinessError, match="DDL"):
            secure_db.execute(text("ALTER TABLE products ADD COLUMN x INTEGER"))
            secure_db.commit()

    def test_select_from_create_table_ok(self, secure_db):
        rows = secure_db.execute(text("SELECT * FROM sqlite_master WHERE name='no_such_table'")).fetchall()
        secure_db.commit()
        assert rows == []

    def test_select_from_drop_table_ok(self, secure_db):
        rows = secure_db.execute(text("SELECT count(*) FROM sqlite_master WHERE name='drop_tmp'")).fetchall()
        secure_db.commit()
        assert rows == [(0,)]


class TestMaintenanceMode:
    """1.1 维护模式豁免 DDL"""

    def test_maintenance_mode_lets_ddl_through(self, secure_db):
        from database import set_maintenance_mode
        set_maintenance_mode(True)
        secure_db.execute(text("CREATE TABLE IF NOT EXISTS _test_ddl_guard (id INTEGER)"))
        secure_db.commit()
        assert secure_db.execute(
            text("SELECT name FROM sqlite_master WHERE name='_test_ddl_guard'")
        ).fetchone() is not None
        secure_db.execute(text("DROP TABLE IF EXISTS _test_ddl_guard"))
        secure_db.commit()
        set_maintenance_mode(False)

    def test_no_maintenance_mode_blocks_ddl(self, secure_db):
        from database import set_maintenance_mode
        from errors import BusinessError
        set_maintenance_mode(False)
        with pytest.raises(BusinessError, match="DDL"):
            secure_db.execute(text("CREATE TABLE IF NOT EXISTS _test_ddl_guard (id INTEGER)"))
            secure_db.commit()


class TestORMMutation:
    """1.2 无令牌拦 ORM add/flush"""


    @pytest.fixture(autouse=True)
    def no_maintenance(self):
        from database import set_maintenance_mode
        set_maintenance_mode(False)

    def test_orm_add_without_token_blocked(self, secure_db):
        from errors import BusinessError
        from models import Product
        p = Product(name="test", sku="TOKEN-DENIED", purchase_price_l3=10, sale_price_l3=20, unit="个", track_inventory_l3=True)
        secure_db.add(p)
        with pytest.raises(BusinessError, match="ORM"):
            secure_db.commit()

    def test_orm_query_read_only_ok(self, secure_db):
        """读路径无令牌放行：先带令牌落一行，再清掉令牌读回来，证明读到的是真数据"""
        from database import _request_write_perm
        from models import Product, Account

        token = _request_write_perm.set(True)
        try:
            acc = Account(name="readonly", type="company", code="readonly",
                          taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
            secure_db.add(acc)
            secure_db.flush()
            secure_db.add(Product(name="可读商品", account_id=acc.id, sku="READONLY-OK",
                                  purchase_price_l3=10, sale_price_l3=20, unit="个",
                                  track_inventory_l3=True))
            secure_db.commit()
        finally:
            _request_write_perm.reset(token)

        # 令牌已复位为 False：读必须放行且返回刚落的那一行
        rows = secure_db.query(Product).filter(Product.sku == "READONLY-OK").all()
        assert [r.sku for r in rows] == ["READONLY-OK"]
