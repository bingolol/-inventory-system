"""Explicit offline SQLite migration: preserve every existing tax declaration row.

Do not invoke this table-rebuild on a running user's database. The caller must
prepare/verify a dedicated stopped copy, old physical seal and backup, and enter
maintenance through the approved migration workflow. No historical source is invented.
"""
from sqlalchemy import inspect
from sqlalchemy.schema import CreateTable, CreateIndex

from services.tax_declaration_versions import DECLARATION_MODELS

_NEW = {'is_current', 'supersedes_id', 'revision_reason', 'revision_request_digest'}


def _index_rows(conn, table):
    return list(conn.exec_driver_sql(f'PRAGMA index_list("{table}")').mappings())


def _period_index(conn, table, row):
    index_name = row['name']
    columns = tuple(x['name'] for x in conn.exec_driver_sql(f'PRAGMA index_info("{index_name}")').mappings())
    return bool(row['unique']) and columns == ('account_id', 'period')


def schema_problems(conn):
    problems = []
    for model in DECLARATION_MODELS.values():
        table = model.__tablename__
        columns = {row['name']: row for row in conn.exec_driver_sql(f'PRAGMA table_info("{table}")').mappings()}
        if not columns.get('is_current', {}).get('notnull'):
            problems.append(f'{table}: 活动版本状态必须有物理非空约束')
        previous_index = False
        for index in _index_rows(conn, table):
            name = index['name']
            index_cols = tuple(item['name'] for item in conn.exec_driver_sql(f'PRAGMA index_info("{name}")').mappings())
            previous_index |= bool(index['unique']) and index_cols == ('supersedes_id',)
        if not previous_index:
            problems.append(f'{table}: 缺前一版本唯一链约束')
        indexes = [row for row in _index_rows(conn, table) if _period_index(conn, table, row)]
        if not indexes or any(not row['partial'] for row in indexes):
            problems.append(f'{table}: 旧整表唯一或缺活动版本唯一约束，须显式离线迁移')
            continue
        for row in indexes:
            sql = conn.exec_driver_sql('SELECT sql FROM sqlite_master WHERE type=? AND name=?', ('index', row['name'])).scalar_one_or_none()
            if not sql or ''.join(sql.lower().split()).split('where')[-1] != 'is_current=1':
                problems.append(f'{table}: 活动版本唯一约束表达式不一致')
    if inspect(conn).has_table('account_moves'):
        columns = {item['name'] for item in inspect(conn).get_columns('account_moves')}
        index = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_account_moves_tax_declaration_effect'").scalar_one_or_none()
        expected = 'tax_declaration_idisnotnull'
        if 'tax_declaration_id' not in columns or not index or ''.join(index.lower().split()).split('where')[-1] != expected:
            problems.append('account_moves: 缺税申报明确版本物理索引，须离线迁移')
    if inspect(conn).has_table('tax_payment_registrations'):
        cols = {item['name'] for item in inspect(conn).get_columns('tax_payment_registrations')}
        if {'declaration_id','registration_request_digest'} - cols:
            problems.append('tax_payment_registrations: 缺明确原申报及原请求字段，须离线迁移')
    return problems


def run(engine):
    """Rebuild only the three exact old declaration tables in one explicit transaction."""
    with engine.connect() as conn:
        fk = conn.exec_driver_sql('PRAGMA foreign_keys').scalar_one()
        conn.commit()
        conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
        conn.commit()
        try:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            for model in DECLARATION_MODELS.values():
                table = model.__tablename__
                if not inspect(conn).has_table(table):
                    raise RuntimeError(f'旧库缺税务表 {table}；不得推测历史')
                indexes = [row for row in _index_rows(conn, table) if _period_index(conn, table, row)]
                if indexes and all(row['partial'] for row in indexes):
                    continue
                if not indexes or not any(not row['partial'] for row in indexes):
                    raise RuntimeError(f'{table}: 原唯一约束不明确，停迁移待人工核验')
                source_columns = {item['name'] for item in inspect(conn).get_columns(table)}
                current_columns = set(model.__table__.columns.keys())
                if source_columns - current_columns or (current_columns - source_columns) - _NEW:
                    raise RuntimeError(f'{table}: 旧列与模型不匹配，停迁移待核')
                if 'is_current' in source_columns:
                    condition = ['is_current IS NOT 1']
                    condition += [f'"{name}" IS NOT NULL' for name in sorted(_NEW & source_columns - {'is_current'})]
                    if conn.exec_driver_sql(f'SELECT 1 FROM "{table}" WHERE ' + ' OR '.join(condition) + ' LIMIT 1').first():
                        raise RuntimeError(f'{table}: 已有版本状态但仍整表唯一，不能自动迁移')
                temporary = f'{table}_versions_migration'
                if inspect(conn).has_table(temporary):
                    raise RuntimeError(f'{temporary}: 已有残留临时表，停迁移')
                ddl = str(CreateTable(model.__table__).compile(engine)).replace(f'CREATE TABLE {table} ', f'CREATE TABLE {temporary} ', 1)
                conn.exec_driver_sql(ddl)
                names = ', '.join(f'"{name}"' for name in sorted(source_columns))
                conn.exec_driver_sql(f'INSERT INTO "{temporary}" ({names}) SELECT {names} FROM "{table}"')
                for source, target in ((table, temporary), (temporary, table)):
                    if conn.exec_driver_sql(f'SELECT {names} FROM "{source}" EXCEPT SELECT {names} FROM "{target}" LIMIT 1').first():
                        raise RuntimeError(f'{table}: 原事实有差异，迁移回滚')
                counts = [conn.exec_driver_sql(f'SELECT count(*) FROM "{name}"').scalar_one() for name in (table, temporary)]
                if counts[0] != counts[1]:
                    raise RuntimeError(f'{table}: 原记录数有差异，迁移回滚')
                conn.exec_driver_sql(f'DROP TABLE "{table}"')
                conn.exec_driver_sql(f'ALTER TABLE "{temporary}" RENAME TO "{table}"')
                for index in model.__table__.indexes:
                    conn.exec_driver_sql(str(CreateIndex(index).compile(engine)))
            if inspect(conn).has_table('account_moves'):
                columns = {item['name'] for item in inspect(conn).get_columns('account_moves')}
                if 'tax_declaration_id' not in columns:
                    # Explicit offline procedure, no historical source backfill.
                    conn.exec_driver_sql('ALTER TABLE account_moves ADD COLUMN tax_declaration_id INTEGER')
                conn.exec_driver_sql('CREATE UNIQUE INDEX IF NOT EXISTS uq_account_moves_tax_declaration_effect ON account_moves (ledger_id, source_type, tax_declaration_id, is_reversal) WHERE tax_declaration_id IS NOT NULL')
            if inspect(conn).has_table('tax_payment_registrations'):
                cols = {item['name'] for item in inspect(conn).get_columns('tax_payment_registrations')}
                for name,sqltype in (('declaration_id','INTEGER'),('registration_request_digest','VARCHAR(64)')):
                    if name not in cols:
                        conn.exec_driver_sql(f'ALTER TABLE tax_payment_registrations ADD COLUMN {name} {sqltype}')
            problems = schema_problems(conn)
            if problems:
                raise RuntimeError('; '.join(problems))
            if conn.exec_driver_sql('PRAGMA foreign_key_check').first() is not None:
                raise RuntimeError('存在外键冲突，迁移回滚并保留原样待核。')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.exec_driver_sql(f'PRAGMA foreign_keys={int(fk)}')
            conn.commit()
