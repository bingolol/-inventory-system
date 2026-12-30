"""Offline synthetic copy of the pre-version table DDL from eef032d; no real data."""
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
import pytest

from migrations.tax_declaration_versions import run, schema_problems

# Exact old unique-column shape; this schema fixture contains no user records.
LEGACY_DDL = [
    '''CREATE TABLE vat_declarations (id INTEGER NOT NULL, account_id INTEGER NOT NULL, period VARCHAR(10) NOT NULL,
    taxpayer_type VARCHAR(20) NOT NULL, total_revenue_l1 NUMERIC(14,2), output_tax_l1 NUMERIC(14,2),
    output_tax_special_l1 NUMERIC(14,2), output_tax_semantics VARCHAR(20), input_tax_l1 NUMERIC(14,2),
    vat_payable_l1 NUMERIC(14,2), declared_vat_l1 NUMERIC(14,2), carry_forward_l1 NUMERIC(14,2),
    period_start DATE NOT NULL, period_end DATE NOT NULL, declared_at DATETIME, source_evidence TEXT,
    form_version VARCHAR(10), verification_status VARCHAR(20) NOT NULL, snapshot_at DATETIME, created_at DATETIME,
    PRIMARY KEY(id), CONSTRAINT uq_vat_declaration_period UNIQUE(account_id, period))''',
    '''CREATE TABLE surcharge_declarations (id INTEGER NOT NULL, account_id INTEGER NOT NULL, period VARCHAR(10) NOT NULL,
    vat_declaration_id INTEGER NOT NULL, vat_payable_l1 NUMERIC(14,2), urban_construction_tax_l1 NUMERIC(14,2),
    education_surcharge_l1 NUMERIC(14,2), local_education_surcharge_l1 NUMERIC(14,2), total_l1 NUMERIC(14,2),
    declared_at DATETIME, source_evidence TEXT, verification_status VARCHAR(20) NOT NULL, notes TEXT,
    status VARCHAR(20), created_at DATETIME, PRIMARY KEY(id),
    CONSTRAINT uq_surcharge_declaration_period UNIQUE(account_id,period))''',
    '''CREATE TABLE income_tax_declarations (id INTEGER NOT NULL, account_id INTEGER NOT NULL, period VARCHAR(10) NOT NULL,
    period_start DATE NOT NULL, period_end DATE NOT NULL, income_type VARCHAR(20) NOT NULL, operating_revenue_l1 NUMERIC(14,2),
    operating_cost_l1 NUMERIC(14,2), tax_and_surcharge_l1 NUMERIC(14,2), operating_expenses_l1 NUMERIC(14,2),
    actual_profit_l1 NUMERIC(14,2), tax_rate_l1 NUMERIC(8,4), tax_payable_l1 NUMERIC(14,2), reduction_amount_l1 NUMERIC(14,2),
    actual_tax_payable_l1 NUMERIC(14,2), cumulative_actual_tax_payable_l1 NUMERIC(14,2), declared_prepaid_cumulative_l1 NUMERIC(14,2),
    special_business_prepaid_l1 NUMERIC(14,2), tax_supplement_l1 NUMERIC(14,2), fact_source VARCHAR(20), form_version VARCHAR(50),
    source_evidence TEXT, notes TEXT, declared_at DATETIME, snapshot_at DATETIME, created_at DATETIME,
    PRIMARY KEY(id), CONSTRAINT uq_income_tax_declaration_period UNIQUE(account_id,period))''',
]
TABLES = ('vat_declarations', 'surcharge_declarations', 'income_tax_declarations')


def _seed(engine):
    with engine.begin() as conn:
        for ddl in LEGACY_DDL:
            conn.exec_driver_sql(ddl)
        conn.exec_driver_sql("""INSERT INTO vat_declarations (id,account_id,period,taxpayer_type,declared_vat_l1,period_start,period_end,
          source_evidence,verification_status,created_at) VALUES (21,3,'2026-Q2','small_scale',100,'2026-04-01','2026-06-30',
          '合成旧VAT原件','verified','2026-07-15 08:00:00')""")
        # The old broken source link must remain exactly as observed, not guessed to match the nearby VAT.
        conn.exec_driver_sql("""INSERT INTO surcharge_declarations (id,account_id,period,vat_declaration_id,urban_construction_tax_l1,
          total_l1,source_evidence,verification_status) VALUES (5,3,'2026-Q2',999,7,12,'合成历史附加','verified')""")
        conn.exec_driver_sql("""INSERT INTO income_tax_declarations (id,account_id,period,period_start,period_end,income_type,
          actual_tax_payable_l1,tax_supplement_l1,source_evidence) VALUES (7,3,'2026-Q2','2026-04-01','2026-06-30','general',87.84,-1.2,'合成CIT原件')""")
        return {table: (list(conn.exec_driver_sql(f'PRAGMA table_info({table})').mappings()),
                        conn.exec_driver_sql(f'SELECT * FROM {table}').tuples().all()) for table in TABLES}


def test_old_three_tax_tables_preserve_all_values_and_exact_dangling_evidence(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path / "synthetic-old-tax.db"}')
    old = _seed(engine)
    with engine.connect() as conn:
        assert any('旧整表唯一' in item for item in schema_problems(conn))
    run(engine)
    run(engine)  # idempotent local migration
    with engine.begin() as conn:
        assert schema_problems(conn) == []
        assert conn.exec_driver_sql('PRAGMA foreign_key_check').all() == []
        for table in TABLES:
            names = ','.join(item['name'] for item in old[table][0])
            assert conn.exec_driver_sql(f'SELECT {names} FROM {table}').tuples().all() == old[table][1]
            assert conn.exec_driver_sql(f'SELECT is_current,supersedes_id,revision_reason,revision_request_digest FROM {table}').tuples().all() == [(1,None,None,None)]
        # Only chronological current versions may coexist; the old physical period uniqueness is gone.
        conn.exec_driver_sql('UPDATE vat_declarations SET is_current=0 WHERE id=21')
        conn.exec_driver_sql("""INSERT INTO vat_declarations (id,account_id,period,taxpayer_type,declared_vat_l1,period_start,period_end,
           verification_status,supersedes_id) VALUES (22,3,'2026-Q2','small_scale',120,'2026-04-01','2026-06-30','verified',21)""")
        with pytest.raises(IntegrityError):
            conn.exec_driver_sql("""INSERT INTO vat_declarations (id,account_id,period,taxpayer_type,period_start,period_end,
                verification_status) VALUES (23,3,'2026-Q2','small_scale','2026-04-01','2026-06-30','pending')""")
        assert conn.exec_driver_sql('SELECT id,is_current,declared_vat_l1 FROM vat_declarations ORDER BY id').tuples().all() == [(21,0,100),(22,1,120)]
    engine.dispose()


def test_ambiguous_legacy_extra_column_stops_all_rebuilds(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path / "synthetic-ambiguous-tax.db"}')
    old = _seed(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql('ALTER TABLE income_tax_declarations ADD COLUMN original_extra_evidence TEXT')
        conn.exec_driver_sql("UPDATE income_tax_declarations SET original_extra_evidence='不能丢这个原件'")
    with pytest.raises(RuntimeError, match='旧列与模型不匹配'):
        run(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT * FROM vat_declarations').tuples().all() == old['vat_declarations'][1]
        assert conn.exec_driver_sql('SELECT original_extra_evidence FROM income_tax_declarations').scalar_one() == '不能丢这个原件'
        assert conn.exec_driver_sql('PRAGMA table_info(vat_declarations)').mappings().all()[-1]['name'] == 'created_at'
    engine.dispose()
