# 启动 KStock 看盘服务（Windows PowerShell）
# 用法：.\start_web.ps1            默认 127.0.0.1:8848 并自动打开浏览器
#       .\start_web.ps1 -Port 9000

param(
    [int]$Port = 8848,
    [string]$HostAddress = "127.0.0.1",
    [string]$ConfigPath = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = "python"
}

$arguments = @("-m", "kstock.web", "--host", $HostAddress, "--port", $Port)
if ($ConfigPath) { $arguments += @("--config", $ConfigPath) }
if (-not $NoBrowser) { $arguments += "--open" }

Write-Host "启动 KStock 看盘服务 -> http://${HostAddress}:${Port}/" -ForegroundColor Cyan
& $python @arguments
