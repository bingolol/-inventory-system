param([switch]$KillOnly)

$port = 8000
$scriptDir = Split-Path $MyInvocation.MyCommand.Path -Parent

# 查找占用端口的进程
$pid = netstat -ano | Select-String ":$port\s" | Select-String "LISTENING" |
  ForEach-Object { $_ -split '\s+' | Select-Object -Last 1 } |
  Select-Object -First 1

if ($pid) {
  Write-Host "[KILL] 杀掉 PID $pid (端口 $port)..." -ForegroundColor Yellow
  Stop-Process -Id $pid -Force -ErrorAction SilentlyContinue
  Start-Sleep 1
} else {
  Write-Host "[OK] 端口 $port 未被占用" -ForegroundColor Green
}

if (-not $KillOnly) {
  Set-Location "$scriptDir\backend"
  Write-Host "[START] 启动 uvicorn (DEV=1, --reload)" -ForegroundColor Cyan
  Write-Host "[HINT] Ctrl+C 停止`n" -ForegroundColor Gray
  $env:DEV = "1"
  # --timeout-keep-alive 另跟 backend/main.py 的 KEEP_ALIVE_TIMEOUT_SECONDS 同值（#236）。
  # uvicorn 默认 5 秒：留开发服务后再取数会被服务端关掉池化连接、
  # 下一次请求 socket hang up。数值漂开由 tests/unit/test_server_keep_alive.py 判红。
  python -m uvicorn main:app --host 127.0.0.1 --port $port --reload --timeout-keep-alive 75
}