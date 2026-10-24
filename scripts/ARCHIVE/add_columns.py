"""为 sale_orders 和 purchase_orders 添加 auto_generated_from 列"""
import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inventory.db")
conn = sqlite3.connect(DB_PATH)
cursor = conn.cursor()

for table in ["sale_orders", "purchase_orders"]:
    # 检查列是否存在
    cursor.execute(f"PRAGMA table_info({table})")
    cols = [row[1] for row in cursor.fetchall()]
    if "auto_generated_from" not in cols:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN auto_generated_from VARCHAR(50)")
        print(f"  {table}: 已添加 auto_generated_from 列")
    else:
        print(f"  {table}: auto_generated_from 列已存在")

conn.commit()
conn.close()
print("完成")
