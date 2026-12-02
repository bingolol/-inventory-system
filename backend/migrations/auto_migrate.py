"""自动检测并添加模型中新增但数据库表缺少的列（仅 SQLite）。

旧库升级给 NOT NULL 列补存量行的值时，只认这里登记的显式回填值——
不从模型默认值猜（声明层已不设默认），也不按列类型猜；没登记就报错，
把「旧数据此刻是什么状态」这个迁移决策留给登记处。
"""

# (表名, 列名) → SQLite DEFAULT 字面量（含引号）
LEGACY_BACKFILL = {
    # 旧库项目全部处于进行中状态，升级即激活
    ("projects", "status"): "'active'",
    # 旧身份记录没有依据文本，空串占位
    ("taxpayer_type_history", "basis"): "''",
    # 旧身份记录一律按未核实处理
    ("taxpayer_type_history", "confirmation_status"): "'unconfirmed'",
    # 红字发票是后有能力：存量票全部是蓝票，事实可推导
    ("invoices", "is_red_invoice"): "0",
    # 归集行计数与结转状态：结转单创建即过账，存量行为 0 行/过账态
    ("project_cost_transfers", "entry_count"): "0",
    # 单号持久序列的起点：存量尚未发放任何号码
    ("document_sequences", "last_number"): "0",
    # 旧流水都是未冲红记录；NULL 会逃出 is_reversed = 0 的部分唯一索引
    ("bank_transactions", "is_reversed"): "0",
    ("project_cost_transfers", "status"): "'posted'",
    # 存量用户一律视为管理员：唯一使用者即系统管理员，新号只能由管理员建出（role='user'）
    ("users", "role"): "'admin'",
    # 存量账号没有失败计数/强制改密状态：从零开始，不因升级被锁或被迫改密
    ("users", "failed_login_count"): "0",
    ("users", "must_change_password"): "0",
    # #305 分配推进状态：先按 pending 落列，repayment_allocations 迁移随后按
    # 分配明细活跃行逐行重算（存量直接偿还补明细后转为 allocated）
    ("personal_advance_repayments", "allocation_status"): "'pending'",
    # 注意：accounts.urban_tax_rate_tier_l3 故意不登记——城建税档次是逐账本的
    # 政策事实，不许迁移代填；旧库缺此列时启动报错，由操作者显式定档后登记。
    # 注意：vat_declarations.form_version 故意不登记——本列上线前的存量快照没有
    # 记录过表版本，填 '2026' 等于替历史断言「当时用的是旧表」。列可空，存量保持
    # NULL 并在读侧标「版本未记录」，这才是事实。
}


def run(engine, Base):
    from sqlalchemy import inspect, text
    inspector = inspect(engine)

    for table_name, mapper in Base.metadata.tables.items():
        if not inspector.has_table(table_name):
            continue
        db_cols = {col["name"] for col in inspector.get_columns(table_name)}
        model_cols = {col.name for col in mapper.columns}

        missing = model_cols - db_cols
        if not missing:
            continue

        for col_name in missing:
            col_obj = mapper.columns[col_name]
            col_type = col_obj.type.compile(engine.dialect)
            default = ""
            if col_obj.default is not None and hasattr(col_obj.default, "arg"):
                val = col_obj.default.arg
                if isinstance(val, bool):
                    default = f" DEFAULT {1 if val else 0}"
                elif isinstance(val, (int, float)):
                    default = f" DEFAULT {val}"
                elif isinstance(val, str):
                    default = f" DEFAULT '{val}'"
            elif not col_obj.nullable:
                key = (table_name, col_name)
                if key in LEGACY_BACKFILL:
                    default = f" DEFAULT {LEGACY_BACKFILL[key]}"
                else:
                    raise RuntimeError(
                        f"旧库缺 NOT NULL 列 {table_name}.{col_name}，且迁移回填未登记："
                        "请在 migrations/auto_migrate.py 的 LEGACY_BACKFILL 显式登记存量行的"
                        "回填值（不许按列类型或模型默认猜）")
            nullable = "" if col_obj.nullable else " NOT NULL"
            sql = f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}{default}{nullable}"
            with engine.connect() as conn:
                conn.execute(text(sql))
                conn.commit()
            print(f"[AutoMigrate] {table_name}: added column {col_name} ({col_type})")
