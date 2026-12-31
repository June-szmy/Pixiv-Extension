<#
.SYNOPSIS
    一键停止所有正在运行的 piext 进程（WebUI 与发送器）。
#>
[CmdletBinding()]
param(
    [switch]$NoPause,
    [int]$Port = 8765
)

[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

& (Join-Path $PSScriptRoot '启动.ps1') -Stop -Port $Port
if (-not $NoPause) {
    pause
}
