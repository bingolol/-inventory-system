"""解析 BS - 处理转义 JSON"""
import json

bs_file = r"C:\Users\Administrator\AppData\Local\Temp\trae\toolcall-output\24843d3e-36de-42d9-bd93-462ad87059db.txt"
with open(bs_file, "r", encoding="utf-8") as f:
    content = f.read()

# 格式: The MCP server responded with: [{"type":"text","text":"{\"ok\": ..."}]
# 找 "text":" 后的内容
idx = content.find('"text":"')
if idx >= 0:
    # 从 "text":" 后开始
    json_start = idx + len('"text":"')
    # 找到结束 "}]}  前的最后一个 "
    # JSON 是转义的，找末尾 "}]}" 前的转义引号
    end_marker = '"}]}'
    end_idx = content.rfind(end_marker)
    if end_idx > 0:
        json_escaped = content[json_start:end_idx]
        # 反转义： \" -> ", \\ -> \
        json_str = json_escaped.replace('\\"', '"').replace('\\\\', '\\')
        bs = json.loads(json_str)

        print("=== summary ===")
        for k, v in bs.get("summary", {}).items():
            print(f"  {k}: {v}")

        print("\n=== 顶层 keys ===")
        for k in bs.keys():
            print(f"  {k}")

        print("\n=== balance_sheet 字段值 ===")
        for k, v in bs.get("balance_sheet", {}).items():
            if isinstance(v, dict) and "value" in v:
                print(f"  {k}: {v['value']}")
            elif isinstance(v, (int, float, str)):
                print(f"  {k}: {v}")

        # 查找对账字段
        for key in ["reconciliation", "reconcile", "check", "balance_check", "verification"]:
            if key in bs:
                print(f"\n=== {key} ===")
                recon = bs[key]
                if isinstance(recon, dict):
                    for k, v in recon.items():
                        if isinstance(v, (int, float, str, bool)):
                            print(f"  {k}: {v}")
                        elif isinstance(v, list):
                            print(f"  {k}: list[{len(v)}]")
                            for item in v[:5]:
                                if isinstance(item, dict):
                                    print(f"    {item}")
    else:
        print("未找到结束标记")
else:
    print("未找到 text 字段")
