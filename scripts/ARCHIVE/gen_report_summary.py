"""读取 BS 和 IS 报表 JSON，提取关键填报数据"""
import json
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# BS 文件
bs_file = r"C:\Users\Administrator\AppData\Local\Temp\trae\toolcall-output\4a0637b7-1ce9-44e8-ba37-60565048b6c0.txt"
# IS 文件
is_file = r"C:\Users\Administrator\AppData\Local\Temp\trae\toolcall-output\575d5876-284e-4ed9-a3c4-81ca63a70d58.txt"

def load_mcp_json(filepath):
    """解析 MCP 返回的 JSON"""
    with open(filepath, 'r', encoding='utf-8') as f:
        content = f.read()
    # MCP 包装: [{"type":"text","text":"{...}"}]
    wrapper = json.loads(content)
    inner_json = wrapper[0]["text"]
    return json.loads(inner_json)

print("=" * 70)
print("资产负债表 (2026-06-30)")
print("=" * 70)
bs = load_mcp_json(bs_file)
print(f"\n【概要】")
for k, v in bs.get("summary", {}).items():
    print(f"  {k}: {v}")

print(f"\n【资产负债表明细】")
bs_data = bs.get("balance_sheet", {})
# 按资产、负债、权益分类显示
for key, val in bs_data.items():
    if isinstance(val, dict) and "value" in val:
        v = val["value"]
        if isinstance(v, (int, float)) and v != 0:
            print(f"  {key}: {v}")

print("\n" + "=" * 70)
print("利润表 (2026-06-01 ~ 2026-06-30)")
print("=" * 70)
is_data = load_mcp_json(is_file)
print(f"\n【概要】")
for k, v in is_data.get("summary", {}).items():
    print(f"  {k}: {v}")

print(f"\n【利润表明细】")
is_stmt = is_data.get("income_statement", {})
for key, val in is_stmt.items():
    if isinstance(val, dict) and "value" in val:
        v = val["value"]
        if isinstance(v, (int, float)) and v != 0:
            print(f"  {key}: {v}")

# BS 平衡验证
print("\n" + "=" * 70)
print("平衡验证")
print("=" * 70)
s = bs.get("summary", {})
ta = s.get("total_assets", 0)
tl = s.get("total_liabilities", 0)
te = s.get("total_equity", 0)
print(f"  资产总计: {ta}")
print(f"  负债合计: {tl}")
print(f"  权益合计: {te}")
print(f"  负债+权益: {tl + te}")
print(f"  差额(资产-负债-权益): {ta - tl - te}")
