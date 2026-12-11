# 归档：AI 侧 HTTP 通道的操作模板（已停用）

这些文件是 AI 通过 HTTP 接口操作本系统的模板与验证脚本，**现已停用**。

## 为什么停用

系统只接受两种操作入口：**前端界面**（`X-Operator: user`）与 **MCP 工具**。
AI 侧的 HTTP 写通道已关闭——用 `X-Operator: ai` 调用任何写接口都会直接 403，
并提示改走 MCP。

停用理由：MCP 的工具契约直接给出工具名、必填参数与合法值，AI 不必读 20 份模板、
不必手拼请求体与确认令牌；两条通道还会让同一套业务规则存在两种调用形态，
确认闸也要维护两遍。收敛成一条后，AI 的能力发现就是 MCP 的 `tools/list`。

## 这些文件现在还有什么用

只作历史参考：想查「某个业务在 HTTP 时代是怎么调的」可以看，但**不要照着调**，
会 403。当前可用能力一律以 MCP 的 `tools/list` 为准。

## 相关变更

- `backend/ai_gateway.py`：`X-Operator` 非 `user` 的写请求一律 403
- `backend/routers/ai_capabilities.py`：`GET /api/_ai/capabilities` 改为说明性返回，
  指向 MCP 的 `tools/list`
- `.agents/skills/finance-agent/SKILL.md`：AI 行为规则改为「只用 MCP 业务工具」
- 确认闸从 HTTP 中间件下沉到命令层，MCP 的不可逆操作同样要人确认
