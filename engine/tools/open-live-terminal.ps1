param(
    [ValidateSet("task-agent-execute", "pipeline")]
    [string]$Stage = "task-agent-execute",

    [string]$InputPath
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$pythonCommand = Get-Command python -ErrorAction Stop

function Quote-PowerShellLiteral([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

$quotedProject = Quote-PowerShellLiteral $projectRoot
$quotedPython = Quote-PowerShellLiteral $pythonCommand.Source
$quotedFactory = Quote-PowerShellLiteral (Join-Path $projectRoot "factory.py")

if (-not $InputPath) {
    throw "阶段 '$Stage' 要求使用 -InputPath 指向 manifest JSON 文件。"
}
$resolvedInput = (Resolve-Path -LiteralPath $InputPath).Path
$quotedInput = Quote-PowerShellLiteral $resolvedInput
$command = @"
`$Host.UI.RawUI.WindowTitle = 'Go 数据工厂 - $Stage（实时）'
Set-Location -LiteralPath $quotedProject
Write-Host '单次 Task Agent 模式：显示并保存唯一提示词、命令、JSONL 与 stderr。' -ForegroundColor Cyan
& $quotedPython $quotedFactory $Stage $quotedInput --live
Write-Host ''
Write-Host '阶段已完成。窗口将保持打开，便于检查。' -ForegroundColor Green
"@

$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
# 直接启动 PowerShell。在 Windows 11 上它会由系统配置的默认终端承载，
# 同时避开 wt.exe 容易出错的嵌套参数解析。
$powerShell = (Get-Command powershell.exe -ErrorAction Stop).Source
$process = Start-Process -FilePath $powerShell -ArgumentList (
    "-NoExit -NoProfile -EncodedCommand " + $encoded
) -PassThru

Write-Host "已打开可见终端：阶段=$Stage 进程号=$($process.Id)"
