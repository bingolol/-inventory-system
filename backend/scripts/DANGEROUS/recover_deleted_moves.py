"""用 Python 从 SQLite 文件中恢复已删除的 account_moves 数据"""
import os, struct, re
from decimal import Decimal

backend_dir = os.path.dirname(os.path.abspath(__file__))
db_path = os.path.join(backend_dir, "inventory.db")

# 读取整个文件
with open(db_path, "rb") as f:
    data = f.read()

print(f"文件大小: {len(data)} bytes")

# SQLite 页大小通常是 4096
# 搜索 account_moves 表中的记录格式
# account_moves 的列: id, name, ledger_id, date_l1, source_model, source_id, is_reversal, ...

# 搜索所有 move name (格式: XXXX-2026-XXXX)
pattern = rb'([A-Z]+)-2026-(\d{4})'
matches = list(re.finditer(pattern, data))
print(f"\n找到 {len(matches)} 个 move name 匹配")

# 去重
names = set()
for m in matches:
    name = m.group(0).decode()
    names.add(name)

print(f"去重后: {len(names)} 个不同的 move name")

# 按类型分组
from collections import defaultdict
by_type = defaultdict(list)
for name in sorted(names):
    prefix = name.split("-")[0]
    by_type[prefix].append(name)

for prefix, name_list in sorted(by_type.items()):
    print(f"\n  {prefix}: {len(name_list)} 个")
    for n in name_list[:5]:
        print(f"    {n}")
    if len(name_list) > 5:
        print(f"    ... 还有 {len(name_list)-5} 个")

# 搜索 ledger_id=2 的相关数据
# 在 SQLite 中，整数 2 的 record 格式可能是 0x02
# 搜索 "巧游电子" 或 "巧游" 确认数据存在
qyou_patterns = [b"\xe5\xb7\xa7\xe6\xb8\xb8", b"\xe5\xb7\xa7\xe6\xb8\xb8\xe7\x94\xb5\xe5\xad\x90"]
for p in qyou_patterns:
    count = data.count(p)
    if count > 0:
        pos = data.find(p)
        print(f"\n找到 '巧游' {count} 次, 首次位置 {pos}")

# 搜索已知的发票号
invoice_patterns = [b"26117000000605776711", b"26117000000919330358", b"26517000000432107562"]
for p in invoice_patterns:
    count = data.count(p)
    if count > 0:
        pos = data.find(p)
        print(f"找到发票号 {p.decode()} {count} 次, 首次位置 {pos}")

# 搜索已知的金额
amount_patterns = [b"35015.04", b"20600", b"1236", b"43.26", b"9755.03"]
for p in amount_patterns:
    count = data.count(p)
    if count > 0:
        pos = data.find(p)
        print(f"找到金额 {p.decode()} {count} 次, 首次位置 {pos}")
