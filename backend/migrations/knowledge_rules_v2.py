"""#36 四表迁移：旧版单表 knowledge_rules 保留为 legacy，再建新表。"""
from datetime import datetime

from sqlalchemy import inspect, text


def run(engine, Base) -> None:
    """检测旧版 knowledge_rules（缺 domain 列）并改名保留，避免丢数据。"""
    inspector = inspect(engine)
    if not inspector.has_table('knowledge_rules'):
        return
    columns = {column['name'] for column in inspector.get_columns('knowledge_rules')}
    if 'domain' in columns:
        return

    legacy = f"knowledge_rules_legacy_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    with engine.connect() as conn:
        conn.execute(text(f'ALTER TABLE knowledge_rules RENAME TO {legacy}'))
        indexes = conn.execute(text(f"PRAGMA index_list('{legacy}')")).fetchall()
        for index in indexes:
            name = index[1]
            if not name.startswith('sqlite_autoindex'):
                conn.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
        conn.commit()
    print(f'[KnowledgeRulesV2] 旧表已保留为 {legacy}')
