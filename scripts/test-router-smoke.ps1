# 路由层冒烟测试 - 日常 dev 快速发现 router 层 NameError/ImportError
#
# 运行：./scripts/test-router-smoke.ps1
# 预算：< 30 秒
# 覆盖：purchases / finance_api / reconciliations / export 四个 router 的代表性测试
#
# 选型原则：
# - 优先 GET/列表类只读测试（不依赖复杂业务前置数据）
# - 避开已知 fixture 问题（如 test_accounting_check 需要 FixedAsset 种子数据）
# - 与 L1 编译检查互补：L1 只验证模块导入，本脚本验证路由函数可被调用
#
# 配套：backend/main.py 的 _run_truth_source_hard_constraints 已在启动时
#       跑 ruff F821（捕获 undefined name），本脚本在 dev 阶段补充运行时验证。

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot

Write-Host "🧪 Router 层冒烟测试（预算 < 30 秒）..." -ForegroundColor Cyan
Push-Location $projectRoot
try {
    python -m pytest `
        tests/integration/test_purchases_router.py `
        tests/integration/test_finance_api.py `
        tests/integration/test_reconciliations.py `
        tests/integration/test_export.py `
        -q --tb=short --no-header
    $exitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}

if ($exitCode -eq 0) {
    Write-Host "✅ Router 冒烟测试通过" -ForegroundColor Green
}
else {
    Write-Host "❌ Router 冒烟测试失败（exit $exitCode）" -ForegroundColor Red
    exit $exitCode
}
