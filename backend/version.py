"""版本号里由人决定的部分（#403）

只有主版本与发布标签是手写的；构建号、提交号、构建日期由
`scripts/write_build_version.py` 在构建时从 git 与当天日期自动写入
`backend/build_version.py`，不需要手改。

改主版本 = 语义上有大变化（例如整体改版）；日常每次发布只换构建号。
"""

# 主版本：产品对外的大版本，不随每次发布变动
MAJOR_VERSION = "0"

# 构建号：每次出包时由构建脚本按 --build 参数写入；缺省取当前日期倒序无意义，
# 这里只放一个占位，真实值在 backend/build_version.py 的 BUILD_INFO 里。
DEFAULT_BUILD_NUMBER = "0"
