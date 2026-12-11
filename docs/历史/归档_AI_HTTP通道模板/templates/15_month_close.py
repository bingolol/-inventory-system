"""模板 15：月结

业务流程：读取月结预检 → 处理阻断项 → 确认后执行月结。
已有但未确认的银行调节表会阻断月结，未开始对账应如实告知。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _client import post


def run_month_close(period):
    """执行月结（按顺序自动完成）：
    1. 固定资产折旧计提
    2. 增值税结转（销项-进项，含留抵）
    3. 附加税计提（城建税、教育费附加等）
    4. 所得税预提（按利润总额计算）
    5. 损益结转

    走 POST /api/finance/month-close

    先读取月结预检。已有但未确认的银行调节表会阻断月结。

    参数：
        period: 结账期间 "YYYY-MM"（如 "2026-06"）
    """
    return post("/api/finance/month-close", {"period": period})


# === 端到端示例 ===
if __name__ == "__main__":
    from _client import set_account
    set_account(1)

    print("执行 6 月结账")
    mc = run_month_close(period="2026-06")
    print(f"   {mc}")
