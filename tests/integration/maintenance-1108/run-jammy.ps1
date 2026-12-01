param(
    [string]$Distro = 'LightBelt-Audio-Jammy-20261129',
    [string]$Python = '/tmp/light-belt-1108-venv/bin/python',
    [switch]$Baseline
)

$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..\..')).Path
$drive = $repo.Substring(0, 1).ToLowerInvariant()
$repoWsl = "/mnt/$drive$($repo.Substring(2).Replace('\', '/'))"

$logDirectory = Join-Path $repo 'tmp\maintenance-1108-av'
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$logName = if ($Baseline) { 'jammy-baseline.log' } else { 'jammy-current.log' }
$logPath = Join-Path $logDirectory $logName
$sourceRoot = $repoWsl
if ($Baseline) {
    $sourceRoot = "$repoWsl/tmp/maintenance-1108-av/source-head"
}

$wslArgs = @(
    '-d', $Distro,
    '-u', 'root',
    '--',
    'env', "LIGHT_BELT_PROBE_PYTHON=$Python",
    'bash', "$repoWsl/tests/integration/maintenance-1108/run-isolated.sh",
    $repoWsl, $sourceRoot
)
if ($Baseline) {
    $wslArgs += '--baseline'
}

& wsl.exe @wslArgs 2>&1 | Tee-Object -FilePath $logPath
$result = $LASTEXITCODE
Write-Output "Jammy integration exit code $result. Log saved to $logPath"
exit $result
