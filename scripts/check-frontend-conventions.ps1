# 前端规范机械检查（防复发门禁）
# 规则来源: docs/规范/前端规范.md §5「列表页与 CRUD 弹窗规范」（开发规范同节只留指针）
# 用法: powershell -ExecutionPolicy Bypass -File scripts/check-frontend-conventions.ps1
# 退出码 0=通过, 1=有违规
#
# 允许清单 = 尚未迁移的存量页面（技术债基线）。迁移完成后从清单移除对应条目；
# 全部清单为空时门禁即对全站生效。新增页面不得加入清单。

$root = Split-Path -Parent $PSScriptRoot
$srcDir = Join-Path $root "frontend/src"
$fail = 0

# ── A. 手写筛选栏（必须用 components/FilterBar.vue） ──
# FilterBar.vue 自身渲染 .filter-bar 类，永久豁免；2026-10-24 P2 收尾后存量清单清零
$allowA = @('FilterBar.vue')
Get-ChildItem $srcDir -Filter *.vue -Recurse | ForEach-Object {
  if ($allowA -contains $_.Name) { return }
  if (Select-String -Path $_.FullName -Pattern 'class="filter-bar"' -Quiet) {
    Write-Output "[违规A] $($_.Name): 手写筛选栏 → 改用 components/FilterBar.vue"
    $fail = 1
  }
}

# ── B. 金额 toLocaleString（必须用 utils/format.js 的 formatMoney） ──
$allowB = @('Dashboard.vue')
Get-ChildItem $srcDir -Filter *.vue -Recurse | ForEach-Object {
  if ($allowB -contains $_.Name) { return }
  if (Select-String -Path $_.FullName -Pattern 'toLocaleString' -Quiet) {
    Write-Output "[违规B] $($_.Name): toLocaleString 金额格式化 → 改用 formatMoney"
    $fail = 1
  }
}

# ── C. el-pagination 未走 usePagination（分页状态必须用 composable） ──
$allowC = @()
Get-ChildItem $srcDir -Filter *.vue -Recurse | ForEach-Object {
  if ($allowC -contains $_.Name) { return }
  $hasPager = Select-String -Path $_.FullName -Pattern '<el-pagination' -Quiet
  $usesComposable = (Select-String -Path $_.FullName -Pattern 'usePagination|useList|useOrderPage' -Quiet)
  if ($hasPager -and -not $usesComposable) {
    Write-Output "[违规C] $($_.Name): 手写分页 → 改用 composables/usePagination.js"
    $fail = 1
  }
}

# ── D. 前端出现 23:59:59 字面量（日期边界统一由后端/utils/date 提供） ──
Get-ChildItem $srcDir -Recurse -Include *.vue, *.js | Where-Object { $_.FullName -notmatch 'node_modules' } | ForEach-Object {
  if (Select-String -Path $_.FullName -Pattern '23:59:59' -Quiet) {
    Write-Output "[违规D] $($_.Name): 前端硬编码 23:59:59 → 用 utils/date 或后端期间参数"
    $fail = 1
  }
}

if ($fail -eq 0) { Write-Output "前端规范检查通过（允许清单: A=$($allowA.Count) B=$($allowB.Count) C=$($allowC.Count)）" }
exit $fail
