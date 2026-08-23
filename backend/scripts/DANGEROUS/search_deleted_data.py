"""搜索主库文件中已删除的数据（SQLite 删除只是标记，数据还在空闲页中）"""
import os

backend_dir = os.path.dirname(os.path.abspath(__file__))
db_path = os.path.join(backend_dir, "inventory.db")

# 搜索已知的 move name
search_terms = [b"SALE-2026-0226", b"GEN-2026-0070", b"TAX-2026-0005",
                b"PURCHASE-2026-0044", b"BNK-2026-0009",
                b"FA-2026-0002", b"period_close"]

print(f"搜索主库文件: {db_path}")
print(f"文件大小: {os.path.getsize(db_path)} bytes")

with open(db_path, "rb") as f:
    data = f.read()

print(f"\n搜索 {len(search_terms)} 个关键词:")
for term in search_terms:
    count = data.count(term)
    if count > 0:
        # 找到第一个位置
        pos = data.find(term)
        print(f"  {term.decode()}: 找到 {count} 次, 首次位置 {pos} (offset 0x{pos:X})")
    else:
        print(f"  {term.decode()}: 未找到")

# 也搜索 WAL 文件
wal_path = os.path.join(backend_dir, "inventory.db-wal")
if os.path.exists(wal_path):
    print(f"\n搜索 WAL 文件: {wal_path}")
    print(f"文件大小: {os.path.getsize(wal_path)} bytes")
    with open(wal_path, "rb") as f:
        wal_data = f.read()

    for term in search_terms:
        count = wal_data.count(term)
        if count > 0:
            pos = wal_data.find(term)
            print(f"  {term.decode()}: 找到 {count} 次, 首次位置 {pos} (offset 0x{pos:X})")
        else:
            print(f"  {term.decode()}: 未找到")
