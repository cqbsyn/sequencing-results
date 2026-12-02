param(
    [Parameter(Mandatory = $true)][string]$PythonExe,
    [Parameter(Mandatory = $true)][string]$Root,
    [Parameter(Mandatory = $true)][string]$Credentials,
    [Parameter(Mandatory = $true)][string]$Token,
    [Parameter(Mandatory = $true)][string]$After,
    [string[]]$DownloadHost = @()
)

$ErrorActionPreference = 'Stop'
$intakeScript = Join-Path $PSScriptRoot 'intake.py'
$scannerArgs = @('--root', $Root, 'scan-gmail', '--credentials', $Credentials, '--token', $Token, '--after', $After)
foreach ($vendorHost in $DownloadHost) {
    $scannerArgs += @('--download-host', $vendorHost)
}
$resultJson = & $PythonExe -X utf8 $intakeScript @scannerArgs
$scanExit = $LASTEXITCODE
if (-not $resultJson) { exit $scanExit }
$resultJson
$report = $resultJson | ConvertFrom-Json
$lines = @(
    $report.new_results | Where-Object { $_.new_messages -eq 1 } | ForEach-Object {
        $blocked = @($_.missing_mapping) + @($_.mapping_conflicts) + @($_.reference_unavailable)
        if ($blocked.Count -gt 0) {
            $show = ($blocked | Select-Object -First 4) -join '、'
            "$($_.order) 参考映射或文件待处理 $($blocked.Count) 项 ($show)"
        } elseif ($_.warning) {
            "$($_.order) $($_.warning)"
        } else {
            "$($_.order) 参考映射齐全"
        }
    }
)
if ($report.errors) { $lines += "本轮有 $($report.errors.Count) 项读取或处理异常" }
if ($lines.Count -gt 0) {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $notification = New-Object System.Windows.Forms.NotifyIcon
    try {
        $notification.Icon = [System.Drawing.SystemIcons]::Information
        $notification.Visible = $true
        $notification.BalloonTipTitle = '测序结果'
        $message = $lines -join [Environment]::NewLine
        $notification.BalloonTipText = $message.Substring(0, [Math]::Min(230, $message.Length))
        $notification.ShowBalloonTip(6000)
        Start-Sleep -Milliseconds 6500
    } finally {
        $notification.Dispose()
    }
}
exit $scanExit
