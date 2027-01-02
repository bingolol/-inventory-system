"""模型配置缺省（不是法律数值），供模型与政策共同读取。

政策数值仍以 *_facts.py 为准；这里只放“创建业务对象时列默认给什么”，
便于模型层引用同一常量，而不是在列定义里散写 Decimal/布尔字面量。
"""
from decimal import Decimal

# 固定资产残值率列默认：5%；建资产时可显式覆盖。
DEFAULT_SALVAGE_RATE = Decimal("0.05")

# 建账缺省不享受六税两费减半：属配置缺省而非法律数值；
# 减半因子 0.5 在 policy/surcharge_facts.py，不在本文件重复。
DEFAULT_SURCHARGE_HALVED_L3 = False
