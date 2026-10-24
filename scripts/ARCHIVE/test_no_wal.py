"""测试不带 WAL 打开主文件，看是否能恢复数据"""
import sqlite3
import shutil
import os
import tempfile

DB = r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"

# 创建临时目录，只复制主文件（不带 WAL/SHM）
tmp_dir = tempfile.mkdtemp(prefix="db_recover_test_")
tmp_db = os.path.join(tmp_dir, "test_nowan.db")

print(f"复制主文件到: {tmp_db}")
shutil.copy2(DB, tmp_db)

# 确保临时目录没有 WAL/SHM
for ext in ["-wal", "-shm"]:
    f = tmp_db + ext
    if os.path.exists(f):
        os.remove(f)
        print(f"  删除 {ext}")

# 用 immutable 模式打开（只读，不修改）
uri = f"file:{tmp_db}?immutable=1"
conn = sqlite3.connect(uri, uri=True)
cursor = conn.cursor()

print("\n=== 不带 WAL 打开主文件结果 ===\n")

tables = [
    "account_moves", "account_move_lines", "invoices", "sale_orders",
    "purchase_orders", "expenses", "payments", "receipts", "stock_moves",
    "fixed_assets", "personal_advances", "vat_declarations",
    "surcharge_declarations", "bank_transactions", "products", "customers",
    "suppliers", "bank_accounts", "opening_balances",
]

for tbl in tables:
    try:
        cursor.execute(f"SELECT COUNT(*) FROM {tbl}")
        count = cursor.fetchone()[0]
        print(f"  {tbl}: {count}")
    except Exception as e:
        print(f"  {tbl}: 错误 {e}")

# 检查巧游电子的 move
print("\n巧游电子 (account_id=2) 的 move:")
try:
    cursor.execute("SELECT id, name, date_l1, source_model FROM account_moves WHERE ledger_id=2 ORDER BY id DESC LIMIT 10")
    for r in cursor.fetchall():
        print(f"  {r}")
except Exception as e:
    print(f"  错误: {e}")

# 检查 ledger_id 分布
print("\nledger_id 分布:")
try:
    cursor.execute("SELECT ledger_id, COUNT(*) FROM account_moves GROUP BY ledger_id")
    for r in cursor.fetchall():
        print(f"  ledger_id={r[0]}: {r[1]} 个 move")
except Exception as e:
    print(f"  错误: {e}")

conn.close()

# 清理临时文件
try:
    os.remove(tmp_db)
    os.rmdir(tmp_dir)
    print(f"\n已清理临时文件")
except:
    pass

# 现在检查 WAL 文件内容
print("\n=== 检查 WAL 文件 ===")
wal_path = DB + "-wal"
if os.path.exists(wal_path):
    wal_size = os.path.getsize(wal_path)
    print(f"WAL 文件大小: {wal_size} bytes ({wal_size/1024/1024:.2f} MB)")

    # 读取 WAL header 和前几个 frame
    with open(wal_path, "rb") as f:
        header = f.read(32)
        print(f"WAL header (前32字节): {header.hex()}")

        # WAL header 格式:
        # 0-3: magic (0x377f0682 或 0x377f0683)
        # 4-7: file format version
        # 8-11: page size
        # 12-15: checkpoint sequence number
        # 16-19: salt-1
        # 20-23: salt-2
        # 24-27: checksum-1
        # 28-31: checksum-2

        import struct
        magic = struct.unpack(">I", header[0:4])[0]
        fmt_ver = struct.unpack(">I", header[4:8])[0]
        page_size = struct.unpack(">I", header[8:12])[0]
        ckpt_seq = struct.unpack(">I", header[12:16])[0]
        salt1 = struct.unpack(">I", header[16:20])[0]
        salt2 = struct.unpack(">I", header[20:24])[0]

        print(f"  magic: 0x{magic:08x}")
        print(f"  format version: {fmt_ver}")
        print(f"  page size: {page_size}")
        print(f"  checkpoint sequence: {ckpt_seq}")
        print(f"  salt-1: 0x{salt1:08x}")
        print(f"  salt-2: 0x{salt2:08x}")

        # 每个 frame 大小 = 24 (frame header) + page_size
        frame_size = 24 + page_size
        num_frames = (wal_size - 32) // frame_size
        print(f"  frame size: {frame_size}")
        print(f"  WAL 中 frame 数量: {num_frames}")

        # 读取每个 frame 的页号
        print(f"\n  WAL 中的页号列表 (前 20 个):")
        f.seek(32)
        for i in range(min(20, num_frames)):
            frame_header = f.read(24)
            page_num = struct.unpack(">I", frame_header[0:4])[0]
            db_size_after = struct.unpack(">I", frame_header[4:8])[0]
            print(f"    frame {i}: page {page_num}, db_size_after_commit={db_size_after}")
            # 跳过 page data
            f.seek(page_size, 1)
else:
    print("WAL 文件不存在")

# 检查 SHM 文件
shm_path = DB + "-shm"
if os.path.exists(shm_path):
    shm_size = os.path.getsize(shm_path)
    print(f"\nSHM 文件大小: {shm_size} bytes")
